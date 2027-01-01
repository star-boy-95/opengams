//! A small objective can fit entirely inside the stopping tolerances.
//! Repeat the solve with a new objective unit, then check in the original
//! model. Only the objective column changes units.
use super::{Attempt, Claim, Diagnostic, Problem, Result, Solution, Solve, System, quadratic};
use crate::IpoptTolerances;
use crate::auglag::{ObjectiveScale, Offsets};
use crate::clock::Instant;
use crate::error::decided;

pub(super) struct Decision {
    pub result: Solution,
    pub flat: bool,
    pub disputed: bool,
}

impl Decision {
    fn new(result: Solution) -> Self {
        Self {
            result,
            flat: false,
            disputed: false,
        }
    }

    fn from_attempt(attempt: Attempt) -> Self {
        match attempt {
            Attempt::Final(result) => Self::new(result),
            Attempt::Flat(result) => Self {
                flat: true,
                ..Self::new(result)
            },
            Attempt::Disputed(result) => Self {
                disputed: true,
                ..Self::new(result)
            },
            // Only one change of units is permitted. A second request
            // gives no evidence that the stopping tolerance is adequate.
            Attempt::Rescale { first, .. } => Self::refuse(first),
        }
    }

    fn refuse(mut first: Solution) -> Self {
        if first.model_status == 2 {
            first.model_status = 7;
            if first.solve_status == 1 {
                first.solve_status = 4;
            }
        }
        Self::new(first)
    }
}

pub(super) fn in_units(p: &Problem, x: &[f64], scale: ObjectiveScale) -> Result<Problem> {
    let mut next = p.clone();
    for (col, &value) in next.cols.iter_mut().zip(x) {
        col.initial = value;
    }
    scale.apply(&mut next);
    let z = &next.cols[0];
    if !z.initial.is_finite()
        || p.cols[0].lo.is_finite() && !z.lo.is_finite()
        || p.cols[0].up.is_finite() && !z.up.is_finite()
    {
        return Err(Diagnostic::gap(
            p.rows[scale.row].line,
            "objective units exceed floating point range",
        ));
    }
    Ok(next)
}

fn restore(
    p: &Problem,
    s: &Solve,
    unit: ObjectiveScale,
    out: &mut Solution,
    seconds: f64,
) -> Result<()> {
    out.primal[0] /= unit.factor;
    out.objective = Some(out.primal[0]);
    for (i, d) in out.duals.iter_mut().enumerate() {
        if i != unit.row {
            *d /= unit.factor;
        }
    }
    for cost in out.reduced.iter_mut().skip(1) {
        *cost /= unit.factor;
    }
    let mut system = System::new(p, s)?;
    system.limit.seconds = seconds;
    let claim = if out.model_status == 2 {
        let at = system.primal(p, &out.primal)?;
        out.levels = at.levels;
        let left = system.remaining();
        quadratic::unchanged_within(
            p,
            &mut system.graph,
            &out.primal,
            Claim::Minimum(&at.tolerances),
            left,
        )
    } else {
        out.levels = p
            .rows
            .iter()
            .map(|r| {
                r.residual(&out.primal)
                    .map_or(crate::arithmetic::UNDF, |v| v + r.rhs)
            })
            .collect();
        let left = system.remaining();
        quadratic::unchanged_within(p, &mut system.graph, &out.primal, Claim::Infeasible, left)
    };
    if claim != Some(true) {
        out.model_status = 7;
        out.solve_status = 4;
    }
    Ok(())
}

pub(super) fn decide(
    p: &Problem,
    s: &Solve,
    automatic: bool,
    targets: Option<IpoptTolerances>,
    near_bound: bool,
) -> Result<Decision> {
    let started = Instant::now();
    if s.kind != "cns"
        && let Some(offsets) = Offsets::new(p)?
        && crate::proof::constant_objective(p).is_none()
    {
        let mut decision = in_coordinates(&offsets.p, s, automatic, targets, near_bound)?;
        let before = decision.result.model_status;
        let steps = decision.result.iterations;
        if offsets.restore(p, &mut decision.result, s.line).is_ok() {
            decision.disputed |= before != decision.result.model_status;
            return Ok(decision);
        }
        // What this check cannot decide is no reason to lose the solve.
        let mut rest = p.clone();
        let left = |name: &str, used: f64, default: f64| {
            let limit = p.options.get(name).copied().unwrap_or(default);
            (limit - used).max(1.)
        };
        let steps = left("iterlim", f64::from(steps), 100_000.);
        let seconds = left("reslim", started.elapsed().as_secs_f64(), 60.);
        rest.options.insert("iterlim".into(), steps);
        rest.options.insert("reslim".into(), seconds);
        return in_coordinates(&rest, s, automatic, targets, near_bound);
    }
    in_coordinates(p, s, automatic, targets, near_bound)
}

fn in_coordinates(
    p: &Problem,
    s: &Solve,
    automatic: bool,
    targets: Option<IpoptTolerances>,
    near_bound: bool,
) -> Result<Decision> {
    let started = Instant::now();
    let attempt = super::solve_from(p, s, automatic, targets, near_bound, None)?;
    let Attempt::Rescale {
        mut first,
        scale,
        held,
        limit,
        brief,
    } = attempt
    else {
        return Ok(Decision::from_attempt(attempt));
    };
    let steps = limit.saturating_sub(first.iterations);
    let left = || p.options.get("reslim").copied().unwrap_or(60.) - started.elapsed().as_secs_f64();
    let seconds = left();
    if steps <= 0 || seconds <= 0. {
        first.solve_status = if steps <= 0 { 2 } else { 3 };
        return Ok(Decision::refuse(first));
    }
    let Some(mut next) = decided(in_units(p, &first.primal, scale))? else {
        return Ok(Decision::refuse(first));
    };
    next.options.insert("iterlim".into(), f64::from(steps));
    next.options.insert("reslim".into(), seconds);
    let Some(second) = decided(super::solve_from(
        &next, s, false, targets, near_bound, held,
    ))?
    else {
        return Ok(Decision::refuse(first));
    };
    let mut second = Decision::from_attempt(second);
    let out = &mut second.result;
    first.iterations = first.iterations.saturating_add(out.iterations);
    if out.solve_status == 3 || out.solve_status == 2 && !brief {
        first.solve_status = out.solve_status;
    }
    if !matches!(out.model_status, 2 | 3) || out.primal.is_empty() {
        return Ok(Decision::refuse(first));
    }
    out.iterations = first.iterations;
    if decided(restore(p, s, scale, out, left()))?.is_none() {
        return Ok(Decision::refuse(first));
    }
    second.disputed = out.model_status == 7;
    Ok(second)
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::Value;

    fn solve(objective: &str, data: &str) -> Value {
        run(&Job {
            source: format!(
                "variables x,y,z; equation f; f.. z=e={objective}; {data}
                model m/all/; option nlp=ipopt; solve m using nlp min z;"
            ),
            ..Job::default()
        })
    }

    fn available() -> bool {
        opengams_native::nonlinear::available() && opengams_native::precise::available()
    }

    #[test]
    fn large_fixed_terms_do_not_round_away_the_free_variable() {
        if !available() {
            return;
        }
        let source = "Positive variable x; Variables y,z; y.fx=1e16; Equations c,f;
                      c..y-x=e=1e16-1; f..z=e=x; Model m/all/; m.holdfixed=0;
                      option nlp=ipopt; Solve m using nlp minimizing z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let solved = &out["solves"][0];
        assert_eq!(solved["model_status"], 2, "{out}");
        assert_eq!(solved["primal"], serde_json::json!([1., 1e16, 1.]));
        assert_eq!(solved["equation_levels"][0], 1e16);
    }

    #[test]
    fn a_flat_start_must_not_hide_the_entire_objective() {
        if !available() {
            return;
        }
        let out = solve(
            "0.01*(sqr(x)*(sqr(0.3*y-x)-0.05*sqr(x))+power(x,8)+0.01*power(y,8))",
            "",
        );
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{out}");
        assert!((r["objective"].as_f64().unwrap() + 6.039489861267809e-8).abs() < 1e-12);
        assert!(r["primal"][1].as_f64().unwrap().abs() > 0.1);
        assert_eq!(r["duals"][0], 1.);
    }

    #[test]
    fn restored_bounds_and_marginals_use_the_original_units() {
        if !available() {
            return;
        }
        let out = solve("1e-6*x", "x.lo=-2;x.up=4;");
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{out}");
        assert!((r["objective"].as_f64().unwrap() + 2e-6).abs() < 1e-12);
        assert!((r["reduced_costs"][1].as_f64().unwrap() - 1e-6).abs() < 1e-14);
        assert_eq!(r["duals"][0], 1.);
        let bounded = solve("1e-6*sqr(x)", "z.lo=-1; z.up=1;");
        assert_eq!(bounded["solves"][0]["model_status"], 2, "{bounded}");
        assert_eq!(bounded["solves"][0]["objective"], 0.);
    }

    #[test]
    fn a_rounded_plateau_is_left_along_its_slope_in_one_variable() {
        if !available() {
            return;
        }
        let out = solve(
            "1e-6*(1-exp(-sqr((x-10)/5)))",
            "x.l=100; x.lo=1e-5; x.up=200;",
        );
        let solve = &out["solves"][0];
        assert_eq!(solve["model_status"], 2, "{out}");
        assert_eq!(solve["solve_status"], 1);
        let x = solve["primal"][1].as_f64().unwrap();
        assert!((x - 10.).abs() < 1e-6, "{x}");
    }

    #[test]
    fn a_rounded_plateau_in_two_variables_is_not_called_a_minimum() {
        if !available() {
            return;
        }
        let out = solve(
            "1e-6*(1-exp(-sqr((x-10)/5)-sqr((y-10)/5)))",
            "x.l=100; x.lo=1e-5; x.up=200; y.l=100; y.lo=1e-5; y.up=200;",
        );
        let solve = &out["solves"][0];
        assert_eq!(solve["model_status"], 7, "{out}");
        assert_eq!(solve["solve_status"], 4);
    }

    #[test]
    fn power_of_two_rescaling_metamorphic_invariants() {
        if !available() {
            return;
        }
        let go = |source: String| {
            run(&Job {
                source,
                ..Default::default()
            })["solves"][0]
                .clone()
        };
        for (sx, sr, so) in [
            (1., 1., 1.),
            (64., 1. / 64., 64.),
            (1. / 64., 64., 1. / 64.),
            (4096., 1. / 4096., 1. / 1024.),
            (1. / 4096., 4096., 1024.),
        ] {
            let s = go(format!(
                "variables z,x,y; x.lo=0; x.up={}; x.l={}; y.l={}; equations o,c;
                 o.. z=e={so}*(sqr({sx}*x-2)+0.5*sqr({sx}*y-1)); c.. {sr}*({sx}*x+{sx}*y)=e={sr}*4;
                 model m/all/; solve m using nlp min z;",
                10. / sx,
                1. / sx,
                1. / sx
            ));
            let (x, y) = (
                s["primal"][1].as_f64().unwrap() * sx,
                s["primal"][2].as_f64().unwrap() * sx,
            );
            assert!(
                s["model_status"] == 2 && (x - 7. / 3.).abs() < 1e-6 && (y - 5. / 3.).abs() < 1e-6,
                "{s}"
            );
        }
        for sc in [1. / 4096., 1. / 64., 1., 64., 4096.] {
            let st = go(format!(
                "variables z,x; x.lo=0; x.up=1; equations o,c1,c2; o.. z=e={sc}*sqr(x);
                 c1.. {sc}*x=g={sc}*2; c2.. {sc}*x=l={sc}*1; model m/all/; solve m using nlp min z;"
            ))["model_status"]
                .as_i64()
                .unwrap();
            assert!(
                !matches!(st, 1 | 2 | 16),
                "promoted infeasible at {sc}: {st}"
            );
            let s = go(format!(
                "variables z,x,y; x.lo=-1; x.up=1; y.lo=-1; y.up=1; x.l=0; y.l=0;
                 equation o; o.. z=e={sc}*(sqr(x)-sqr(y)); model m/all/; solve m using nlp min z;"
            ));
            assert!(
                s["model_status"] != 2 || s["primal"][2].as_f64().unwrap().abs() > 0.5,
                "{sc}: {s}"
            );
        }
    }

    #[test]
    fn a_plan_in_tiny_units_is_solved_and_a_vanishing_slope_gets_no_wrong_optimum() {
        if !available() {
            return;
        }
        let go = |s: &str| {
            run(&Job {
                source: s.into(),
                ..Default::default()
            })["solves"][0]
                .clone()
        };
        let s = go(
            "set t/1*10/; variables loss,x(t),u(t),rep(t); equations o,e(t),r(t);
             o.. loss =e= sum(t, sqr(x(t)) + 0.5*sqr(u(t)));
             e(t).. x(t) =e= 0.8*x(t-1) - 0.5*u(t) + 5e-5$(ord(t)=1);
             r(t).. rep(t) =e= 2*x(t) + u(t); u.lo(t) = -1; u.up(t) = 1.5e-5;
             model m/all/; solve m using nlp min loss;",
        );
        let loss = s["objective"].as_f64().unwrap();
        assert!(
            s["model_status"] == 2 && (loss / 3.1390060053e-9 - 1.).abs() < 1e-5,
            "{s}"
        );
        let ill = go("variables z,x; x.l=1; x.lo=-10; x.up=10; equation o;
             o.. z =e= 1e6 + 1e-18*sqr(x - 3); model m/all/; solve m using nlp min z;");
        assert!(
            ill["model_status"] != 2 || (ill["primal"][1].as_f64().unwrap() - 3.).abs() < 1e-3,
            "{ill}"
        );
    }
}
