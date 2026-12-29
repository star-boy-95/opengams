//! Local minimum checks for points without a convex dual bound.
//! Curvature tests and nearby starts can disprove a minimum, but do
//! not establish a global bound for a nonconvex objective.
mod geometry;

use super::{Candidate, Diagnostic, Primal, Problem, Result, System, TOL};
use std::f64::consts::SQRT_2;

const DENSE: usize = 2000;
const SMALL: usize = 500;

struct Face {
    scale: Vec<f64>,
    active: Vec<bool>,
    pinned: Vec<bool>,
}

fn ulp(x: f64) -> f64 {
    x.abs().next_up() - x.abs()
}

fn signs(n: usize) -> impl Iterator<Item = f64> {
    (1..=n).map(|i| {
        let phase = i as f64 * SQRT_2;
        (0.5 + 0.5 * phase.fract()).copysign(phase.sin())
    })
}

impl System {
    fn face(&self, c: &Candidate, at: &Primal) -> Face {
        let p = &self.problem;
        let mut scale = Vec::with_capacity(c.primal.len());
        let mut pinned = Vec::with_capacity(c.primal.len());
        for (j, &x) in c.primal.iter().enumerate() {
            let (lo, up) = (p.lower[j], p.upper[j]);
            let span = (up - lo) / 2.;
            let unit = x.abs().max(1.);
            scale.push(if span.is_finite() && span > 0. {
                span.min(unit * 1e6)
            } else {
                unit
            });
            pinned.push(
                lo == up
                    || x - lo <= 1e-7 && c.lower_dual[j] > 1e-4
                    || up - x <= 1e-7 && c.upper_dual[j] > 1e-4,
            );
        }
        let active = at
            .values
            .iter()
            .enumerate()
            .map(|(i, &r)| {
                let m = c.multipliers[i];
                let side = if p.row_lower[i].is_finite() { 1. } else { -1. };
                p.row_lower[i] == p.row_upper[i]
                    || (m * side < 0.
                        && r * side <= 1e-7 * at.norms[i]
                        && m.abs() * at.norms[i] > 1e-4)
            })
            .collect();
        Face {
            scale,
            active,
            pinned,
        }
    }

    fn time_left(&self) -> Result<()> {
        if self.remaining() > 0. {
            Ok(())
        } else {
            Err(Diagnostic::gap(
                self.line,
                "time limit during local descent check",
            ))
        }
    }
    fn clip(&self, x: &mut [f64]) {
        for (j, v) in x.iter_mut().enumerate() {
            *v = v.clamp(self.problem.lower[j], self.problem.upper[j]);
        }
    }
    fn nearby(&mut self, x: &[f64]) -> Vec<Vec<f64>> {
        let steps = signs(x.len())
            .zip(x)
            .map(|(s, v)| s * v.abs().max(1.))
            .collect::<Vec<_>>();
        let mut starts = Vec::new();
        let mut g = vec![0.; self.problem.jacobian.len()];
        for side in [1., -1.] {
            for factor in [1e-2, 1e-4, 1e-6, 1e-8] {
                let mut y = x
                    .iter()
                    .zip(&steps)
                    .map(|(a, d)| a + side * factor * d)
                    .collect::<Vec<_>>();
                self.clip(&mut y);
                if self.residuals(&y).is_ok()
                    && self.graph.jacobian(&y, &mut g)
                    && g.iter().all(|v| v.is_finite())
                {
                    starts.push(y);
                    break;
                }
            }
        }
        starts
    }
    fn moved(&self, x: &[f64], y: &[f64]) -> bool {
        x.iter().zip(y).enumerate().any(|(j, (a, b))| {
            let span = self.problem.upper[j] - self.problem.lower[j];
            (a - b).abs() > (1e-6_f64.min(1e-4 * span)).max(64. * ulp(*a))
        })
    }

    pub(super) fn local_minimum(
        &mut self,
        p: &Problem,
        c: &Candidate,
        at: &Primal,
    ) -> Result<Option<Candidate>> {
        self.time_left()?;
        if self.iterations >= self.limit.iterations {
            return Err(Diagnostic::gap(
                self.line,
                "iteration limit before local descent check",
            ));
        }
        let (j, sign) = self
            .problem
            .objective
            .ok_or_else(|| Diagnostic::gap(self.line, "missing nonlinear objective"))?;
        let x = &c.primal;
        let target = sign * x[j];
        let face = self.face(c, at);
        let modes = self.modes(p, c, at, &face)?;
        self.time_left()?;
        if !modes.flat.is_empty()
            || modes
                .positive
                .iter()
                .any(|m| !m.value.is_finite() || m.vector.iter().any(|v| !v.is_finite()))
        {
            return Err(Diagnostic::gap(
                self.line,
                "weak curvature needs projected descent checks",
            ));
        }
        let inertia = c.iterations > 0 && c.regularization == 0.;
        if x.len() > SMALL && inertia {
            return Ok(None);
        }
        let mut starts = self.nearby(x);
        if let (Some(last), Some(endpoint)) = (starts.last_mut(), modes.endpoint) {
            *last = endpoint;
        }
        let mut solved = false;
        let mut unresolved = false;
        for start in starts {
            if self.remaining() == 0. || self.iterations >= self.limit.iterations {
                break;
            }
            let trial = self.candidate(p, &start, true)?;
            solved |= trial.status == 0;
            let leak = if trial.status == 0 {
                self.leak(&trial)?
            } else {
                0.
            };
            let drop = target - (sign * trial.primal[j] + leak);
            if drop > TOL {
                if self.primal(p, &trial.primal).is_ok() {
                    if trial.status != 0 {
                        return Err(Diagnostic::gap(
                            self.line,
                            "nearby iterate disproves local minimum",
                        ));
                    }
                    return Ok(Some(trial));
                }
            } else if drop + 64. * ulp(target) > TOL && self.moved(x, &trial.primal) {
                unresolved = true;
            }
        }
        if unresolved || (!solved && !inertia) {
            return Err(Diagnostic::gap(
                self.line,
                "inconclusive restarts near nonlinear point",
            ));
        }
        Ok(None)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn nonconvex_minimum_counts_the_two_restarts() {
        if !opengams_native::precise::available()
            || opengams_native::dense::symmetric(vec![1.], 1).is_err()
        {
            return;
        }
        let run = |initial: &str| {
            crate::run(&crate::Job {
                source: format!(
                    "variables x,z; equation f; f.. z=e=sqr(sqr(x)-1); x.l={initial}; model m/all/; option nlp=ipopt; solve m using nlp minimizing z;"
                ),
                options: Default::default(),
            })
        };
        let at_min = run("1.2");
        assert_eq!(at_min["solves"][0]["model_status"], 2, "{at_min}");
        assert_eq!(at_min["solves"][0]["primal"][1], 1.);
        assert_eq!(at_min["state"]["models"]["m"]["results"]["iterusd"], 13.);
        let at_max = run("0");
        if at_max["solves"][0]["model_status"] == 2 {
            assert!(at_max["solves"][0]["objective"].as_f64().unwrap().abs() <= TOL);
        } else {
            assert!(at_max.get("unsupported").is_some());
        }
    }
    #[test]
    fn deterministic_opposite_perturbations() {
        let s = signs(5).collect::<Vec<_>>();
        assert_eq!(s[0], SQRT_2 / 2.);
        assert!(s[1] > 0. && s[2] < 0. && s[3] < 0. && s[4] > 0.);
        assert!(s.iter().all(|v| (0.5..1.).contains(&v.abs())));
        assert_eq!(ulp(-1.), f64::EPSILON);
    }
}
