//! In units of 1e6 and more IPOPT's steps can become too small before it
//! converges. Search once more with every large column counted by its
//! size. A point found that way is only a candidate: it is accepted in
//! the original units, by the same checks as a point found there.
use super::newton::NEAR;
use super::{Candidate, Problem, Result, Solve, System, square, undefined_free_row};
use crate::auglag::{Sizes, change_units, large_units};

/// IPOPT's code for a search direction that became too small.
const TINY_STEP: i32 = 3;

struct Rescaled {
    p: Problem,
    sizes: Sizes,
    system: System,
    start: Vec<f64>,
}

impl Rescaled {
    /// The second search shares the clock and the iterations of the first.
    fn new(first: &System, p: &Problem, s: &Solve, c: &Candidate) -> Result<Option<Self>> {
        if c.status != TINY_STEP
            || first.iterations >= first.limit.iterations
            || first.remaining() <= 0.
            || !c.primal.iter().all(|v| v.is_finite())
        {
            return Ok(None);
        }
        let objective = first.problem.objective;
        let sizes = large_units(p, &c.primal, usize::from(objective.is_some()));
        let mut scaled = p.clone();
        if sizes.is_empty() || change_units(&mut scaled, &c.primal, &sizes).is_none() {
            return Ok(None);
        }
        let mut system = System::new(&scaled, s)?;
        system.problem.objective = objective;
        system.started = first.started;
        system.limit = first.limit;
        system.iterations = first.iterations;
        let start = scaled.cols.iter().map(|v| v.initial).collect();
        Ok(Some(Self {
            p: scaled,
            sizes,
            system,
            start,
        }))
    }

    fn restore(&self, p: &Problem, mut c: Candidate) -> Candidate {
        for (&j, &size) in &self.sizes {
            c.primal[j] *= size;
            c.lower_dual[j] /= size;
            c.upper_dual[j] /= size;
        }
        for (x, v) in c.primal.iter_mut().zip(&p.cols) {
            *x = x.max(v.lo).min(v.up);
        }
        Candidate {
            status: 0,
            iterations: 0,
            ..c
        }
    }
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
        } else if matches!(found.status, 0 | 1 | 6) && solved(&other.p, &found) {
            let found = other.restore(p, found);
            if square::settled(p, &found.primal, s.line, NEAR).is_some() {
                return Ok(found);
            }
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
        let mut found = other.restore(p, found);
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
}
