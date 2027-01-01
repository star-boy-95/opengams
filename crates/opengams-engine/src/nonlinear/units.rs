//! In units of 1e6 and more IPOPT's steps can become too small before it
//! converges. Search once more with every large column counted by its
//! size. A point found that way is only a candidate: it is accepted in
//! the original units, by the same checks as a point found there.
use super::between::Between;
use super::newton::NEAR;
use super::scaling::ProblemScale;
use super::{Candidate, Problem, Result, Solve, System, square, undefined_free_row};

/// IPOPT's code for a search direction that became too small.
const TINY_STEP: i32 = 3;

struct Rescaled {
    p: Problem,
    transform: ProblemScale,
    system: System,
    start: Vec<f64>,
}

impl Rescaled {
    /// The second search shares the clock and the iterations of the first.
    fn new(first: &mut System, p: &Problem, s: &Solve, c: &Candidate) -> Result<Option<Self>> {
        if c.status != TINY_STEP
            || first.iterations >= first.limit.iterations
            || first.remaining() <= 0.
            || !c.primal.iter().all(|v| v.is_finite())
        {
            return Ok(None);
        }
        let objective = first.problem.objective;
        let has_obj = objective.is_some();
        let mut transform = ProblemScale::from_large_units(p, &c.primal, has_obj);
        if has_obj && transform.as_ref().is_none_or(ProblemScale::is_identity) {
            let mut jac = vec![0.; first.problem.jacobian.len()];
            if first.graph.jacobian(&c.primal, &mut jac) && jac.iter().all(|v| v.is_finite()) {
                let act: Vec<_> = (0..p.rows.len())
                    .filter(|&i| p.rows[i].sense != "n")
                    .collect();
                let entries: Vec<_> = first
                    .problem
                    .jacobian
                    .iter()
                    .zip(&jac)
                    .filter_map(|(&[i, j], &v)| Some((*act.get(i as usize)?, j as usize, v)))
                    .collect();
                transform = ProblemScale::from_jacobian_ruiz(p, &c.primal, &entries, true);
            }
        }
        let Some((transform, scaled)) = transform
            .filter(|t| !t.is_identity())
            .and_then(|t| Some((t.clone(), t.scale(p, &c.primal)?)))
        else {
            return Ok(None);
        };
        let mut system = System::new(&scaled, s)?;
        system.problem.objective = objective;
        system.started = first.started;
        system.limit = first.limit;
        system.iterations = first.iterations;
        let start = scaled.cols.iter().map(|v| v.initial).collect();
        Ok(Some(Self {
            p: scaled,
            transform,
            system,
            start,
        }))
    }

    fn restore(&self, p: &Problem, c: Candidate) -> Option<Candidate> {
        let mut restored = self.transform.unscale_candidate(p, &c)?;
        for (x, v) in restored.primal.iter_mut().zip(&p.cols) {
            *x = x.max(v.lo).min(v.up);
        }
        Some(Candidate {
            status: 0,
            iterations: 0,
            ..restored
        })
    }
}

/// Levels from which on the units can stop IPOPT.
const LARGE: f64 = 1e6;
/// Steps for a search in other units before the usual one.
const STEPS: i32 = 200;

/// The solution that IPOPT finds for the equations of a model with large
/// levels if every large column is counted by the size of its start.
pub(super) fn root(p: &Problem, s: &Solve, seconds: f64) -> Option<(Between, i32)> {
    let start = p.cols.iter().map(|v| v.initial.max(v.lo).min(v.up));
    let start: Vec<_> = start.collect();
    if !start.iter().any(|x| x.abs() >= LARGE) {
        return None;
    }
    let transform = ProblemScale::from_large_units(p, &start, false)?;
    if transform.is_identity() {
        return None;
    }
    let scaled = transform.scale(p, &start)?;
    let mut system = System::new(&scaled, s).ok()?;
    system.problem.objective = None;
    system.limit.seconds = seconds;
    system.limit.iterations = system.limit.iterations.min(STEPS);
    let start: Vec<_> = scaled.cols.iter().map(|v| v.initial).collect();
    let found = system.candidate(&scaled, &start, false).ok()?.primal;
    let mut found = transform.unscale_primal(&found)?;
    for (x, v) in found.iter_mut().zip(&p.cols) {
        *x = x.max(v.lo).min(v.up);
    }
    let at = square::settled(p, &found, s.line, NEAR)?;
    Some((at, system.iterations))
}

/// A limit that ends the second search also ends the first one.
fn interrupted(status: i32) -> bool {
    matches!(status, -1 | 5 | -4 | -5)
}

impl System {
    /// A root of a square system, or the last iterate if there is none.
    pub(super) fn root(&mut self, p: &Problem, s: &Solve, start: &[f64]) -> Result<Candidate> {
        let mut c = self.candidate(p, start, false)?;
        let Some(mut other) = Rescaled::new(self, p, s, &c)? else {
            return Ok(c);
        };
        let found = other.system.candidate(&other.p, &other.start, false);
        self.iterations = other.system.iterations;
        // What the second search cannot decide leaves the first result.
        let Ok(found) = found else {
            return Ok(c);
        };
        let solved = |p: &Problem, c: &Candidate| square::solved(p, &c.primal).unwrap_or(false);
        if interrupted(found.status) {
            c.status = found.status;
        } else if matches!(found.status, 0 | 1 | 6)
            && solved(&other.p, &found)
            && let Some(found) = other.restore(p, found)
            && square::settled(p, &found.primal, s.line, NEAR).is_some()
        {
            return Ok(found);
        }
        Ok(c)
    }

    /// Replace the last iterate by a minimum and return its levels. Both
    /// models have to confirm it, each with its own tolerances.
    pub(super) fn minimum_in_units(
        &mut self,
        p: &Problem,
        s: &Solve,
        c: &mut Candidate,
    ) -> Result<Option<Vec<f64>>> {
        let Some(mut other) = Rescaled::new(self, p, s, c)? else {
            return Ok(None);
        };
        let found = other.system.polished(&other.p, &other.start);
        self.iterations = other.system.iterations;
        let Ok(mut found) = found else {
            return Ok(None);
        };
        // Without a solver a refusal does not start a search for a ray.
        let confirmed = found.status == 0
            && !undefined_free_row(&other.p, &found.primal)
            && matches!(
                other.system.verify(&other.p, &mut found, None),
                Ok((2, 1, _))
            );
        self.iterations = other.system.iterations;
        if !confirmed {
            if interrupted(found.status) {
                c.status = found.status;
            }
            return Ok(None);
        }
        let Some(mut found) = other.restore(p, found) else {
            return Ok(None);
        };
        self.elsewhere = true;
        let verdict = self.verify(p, &mut found, None);
        self.elsewhere = false;
        if let Ok((2, 1, levels)) = verdict {
            *c = found;
            return Ok(Some(levels));
        }
        // The point does not stand as written. That is no verdict on the
        // last iterate of the first search, which stays the result.
        self.disputed = false;
        self.descent = true;
        Ok(None)
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::Value;

    fn solve(source: &str) -> Option<Value> {
        (opengams_native::nonlinear::available() && opengams_native::precise::available()).then(
            || {
                run(&Job {
                    source: source.into(),
                    ..Job::default()
                })["solves"][0]
                    .clone()
            },
        )
    }

    const WELFARE: &str = "set i /1*3/; parameter q0(i) /1 2.30821e7, 2 6.64245e7, 3 2.40942e7/,
        p0(i) /1 3.44983, 2 7.08271, 3 8.17426/, el(i) /1 0.975536, 2 1.46408, 3 2.10675/;
        positive variable q(i); variable z; equations o,c,h(i);
        o.. z =e= sum(i, p0(i)*q(i) - 0.5*p0(i)*sqr(q(i))/q0(i)/el(i));
        c.. sum(i, q(i)) =l= 1.71719e8; h(i).. q(i) =l= 2*q0(i);
        model m /all/; option nlp=ipopt; solve m using nlp max z;";

    #[test]
    fn quantities_in_single_units_reach_the_optimum_with_prices_as_written() {
        let Some(out) = solve(WELFARE) else { return };
        assert_eq!(out["model_status"], 2, "{out}");
        assert_eq!(out["solver"], "ipopt");
        assert!((out["objective"].as_f64().unwrap() / 590172095.065 - 1.).abs() < 1e-8);
        // Interior quantities: price = p0*(1 - q/(q0*el)) = resource price 0.
        for (x, q) in out["primal"].as_array().unwrap()[1..].iter().zip([
            2.30821e7 * 0.975536,
            6.64245e7 * 1.46408,
            4.81884e7,
        ]) {
            assert!((x.as_f64().unwrap() / q - 1.).abs() < 1e-6, "{out}");
        }
        let bound = out["duals"].as_array().unwrap().last().unwrap();
        let price = 8.17426 * (1. - 2. / 2.10675);
        assert!((bound.as_f64().unwrap() - price).abs() < 1e-6, "{out}");
    }

    #[test]
    fn a_limit_in_the_second_search_ends_the_first() {
        let Some(out) = solve(&format!("option iterlim=20;{WELFARE}")) else {
            return;
        };
        assert_eq!(out["model_status"], 12, "{out}");
        assert_eq!(out["solve_status"], 2);
    }

    #[test]
    fn a_square_system_in_single_units_is_solved_and_checked_as_written() {
        let model = |total: &str| {
            format!(
                "positive variables x,y,p; equations e,f,g; option cns=ipopt;
                 e.. x=e=6000000*p**0.7; f.. p*y=e=4000000+0.2*p*x; g.. x+y=e={total};
                 x.l=6000000; y.l=4000000; p.l=5; p.lo=0.001;
                 model m/all/; solve m using cns;"
            )
        };
        let Some(out) = solve(&model("600000000")) else {
            return;
        };
        assert_eq!(out["model_status"], 16, "{out}");
        let at = |j: usize| out["primal"][j].as_f64().unwrap();
        assert!((at(0) - 6e6 * at(1).powf(0.7)).abs() < 1e-6 * at(0));
        assert!((at(0) + at(2) - 6e8).abs() < 1.);
        // No positive quantities add up to a negative total.
        let Some(out) = solve(&model("-600000000")) else {
            return;
        };
        assert_ne!(out["model_status"], 16, "{out}");
    }

    #[test]
    fn a_start_far_off_in_large_units_still_leads_to_the_solution() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        // Newton's method fails from here in any unit, and IPOPT in large ones.
        let mut levels = Vec::new();
        for unit in ["1", "1e6", "1e9"] {
            let source = format!(
                "set s /1*6/; alias(s,r); parameters a(s,r),k(s); option seed=597;
                 a(s,r)=round(uniform(0,0.3)/card(s),3); k(s)={unit}*uniformint(20,90);
                 variables x(s),p(s),y; x.l(s)=k(s); p.l(s)=1; p.lo(s)=1e-3; y.l=10*{unit};
                 equations q(s),m(s),i; q(s).. x(s) =e= k(s)*p(s)**0.5;
                 m(s).. x(s) =e= sum(r,a(s,r)*x(r))+y/(card(s)*p(s));
                 i.. y =e= 0.5*sum(s,p(s)*x(s))+10*{unit}; model c /all/; c.reslim=20;
                 solve c using cns;"
            );
            let out = run(&Job {
                source,
                ..Default::default()
            });
            let s = &out["solves"][0];
            assert_eq!(s["model_status"], 16, "{out}");
            let prices = s["columns"].as_array().unwrap().iter();
            let prices = prices.zip(s["primal"].as_array().unwrap());
            let prices = prices.filter(|(c, _)| c[0] == "p");
            levels.push(prices.map(|(_, v)| v.as_f64().unwrap()).collect::<Vec<_>>());
        }
        for other in &levels[1..] {
            for (a, b) in levels[0].iter().zip(other) {
                assert!((a / b - 1.).abs() < 1e-8, "{levels:?}");
            }
        }
    }
}
