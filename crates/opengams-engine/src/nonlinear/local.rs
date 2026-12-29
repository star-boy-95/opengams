//! Local minimum checks for points without a convex dual bound.
//! Curvature tests and nearby starts can disprove a minimum, but do
//! not establish a global bound for a nonconvex objective.
mod geometry;
mod restore;
mod search;

use super::{Candidate, Diagnostic, Primal, Problem, Result, System, TOL};
use std::f64::consts::SQRT_2;

const DENSE: usize = 2000;
pub(super) const SMALL: usize = 500;

// A negative result of a completed descent check is distinct from a
// missing derivative or an unsupported numerical operation.
pub(super) enum Minimum {
    Confirmed,
    Better(Candidate),
    Rejected(&'static str),
}

struct Face {
    scale: Vec<f64>,
    active: Vec<bool>,
    pinned: Vec<bool>,
    near: Vec<bool>,
    equal: Vec<bool>,
    fixed: Vec<bool>,
}
impl Face {
    fn paths(&self) -> Vec<restore::Path<'_>> {
        let mut paths = vec![restore::Path {
            active: &self.active,
            pinned: &self.pinned,
        }];
        if self.near != self.active {
            paths.push(restore::Path {
                active: &self.near,
                pinned: &self.pinned,
            });
        }
        if self.active != self.equal || self.pinned != self.fixed {
            paths.push(restore::Path {
                active: &self.equal,
                pinned: &self.fixed,
            });
        }
        paths
    }
}

use crate::generate::residual::ulp;

fn signs(n: usize) -> impl Iterator<Item = f64> {
    (1..=n).map(|i| {
        let phase = i as f64 * SQRT_2;
        (0.5 + 0.5 * phase.fract()).copysign(phase.sin())
    })
}

impl System {
    // IPOPT's objective tolerance can swallow a whole valley. The
    // reference estimates the objective scale from the raw slopes at
    // the start, the proposed point, and a nearby point. Such models
    // need a solve in different units before keeping an optimum. Even
    // smaller nonzero slopes can signal descent off a rounded plateau.
    pub(super) fn objective_needs_rescaling(
        &self,
        p: &Problem,
        x: &[f64],
        at: &Primal,
    ) -> Result<bool> {
        const TINY_OBJECTIVE: f64 = 1e-2;
        let Some((i, objective, coefficient)) = self.objective_equation(at) else {
            return Ok(false);
        };
        let row = p
            .rows
            .iter()
            .filter(|r| r.sense != "n")
            .nth(i)
            .ok_or_else(|| Diagnostic::gap(self.line, "missing nonlinear objective row"))?;
        if row.affine.is_some() {
            return Ok(false);
        }
        let size_at = |point: &[f64]| {
            let Ok((_, slopes)) = crate::algebra::activity::gradient(&row.folded, point, row.line)
            else {
                return 0.;
            };
            let mut size = 0f64;
            for (j, g) in slopes {
                if j != objective && p.cols[j].lo < p.cols[j].up {
                    size = size.max((g / coefficient).abs() * point[j].abs().max(1.));
                }
            }
            size
        };
        let size = size_at(x);
        if size >= TINY_OBJECTIVE {
            return Ok(false);
        }
        let mut sample: Vec<_> = p.cols.iter().map(|v| v.initial).collect();
        let size = size.max(size_at(&sample));
        if size >= TINY_OBJECTIVE {
            return Ok(false);
        }
        for ((y, &a), v) in sample.iter_mut().zip(x).zip(&p.cols) {
            *y = (a + 0.01 * a.abs().max(1.)).max(v.lo).min(v.up);
        }
        let size = size.max(size_at(&sample));
        if size >= TINY_OBJECTIVE {
            return Ok(false);
        }
        if size > 1e-100 {
            return Ok(true);
        }
        if size > 0. && p.cols.len() <= 16 && p.rows.len() <= SMALL {
            return Err(Diagnostic::gap(
                row.line,
                "rounded objective plateau requires a descent check in original units",
            ));
        }
        Ok(false)
    }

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
        let equal = p
            .row_lower
            .iter()
            .zip(&p.row_upper)
            .map(|(a, b)| a == b)
            .collect::<Vec<_>>();
        let fixed = p
            .lower
            .iter()
            .zip(&p.upper)
            .map(|(a, b)| a == b)
            .collect::<Vec<_>>();
        let mut active = Vec::with_capacity(at.values.len());
        let mut near = Vec::with_capacity(at.values.len());
        for (i, &r) in at.values.iter().enumerate() {
            let m = c.multipliers[i];
            let side = if p.row_lower[i].is_finite() { 1. } else { -1. };
            let binding = |slack: f64, price: f64| {
                m * side < 0. && r * side <= slack * at.norms[i] && m.abs() * at.norms[i] > price
            };
            let hard = equal[i] || binding(1e-7, 1e-4);
            active.push(hard);
            near.push(hard || binding(1e-2, TOL));
        }
        Face {
            scale,
            active,
            pinned,
            near,
            equal,
            fixed,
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
    ) -> Result<Minimum> {
        self.time_left()?;
        if self.iterations >= self.limit.iterations {
            return Ok(Minimum::Rejected(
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
        if modes.flat.iter().flatten().any(|v| !v.is_finite())
            || modes
                .positive
                .iter()
                .any(|m| !m.value.is_finite() || m.vector.iter().any(|v| !v.is_finite()))
        {
            return Err(Diagnostic::gap(
                self.line,
                "non-finite reduced Hessian direction",
            ));
        }
        let probe = self.probe(p, c, at, &face, &modes)?;
        self.time_left()?;
        let inertia = c.iterations > 0 && c.regularization == 0.;
        let weak = !modes.flat.is_empty();
        self.weak = weak;
        self.descent = modes.negative || probe.descent.is_some();
        let large = x.len().max(at.values.len()) > DENSE;
        if x.len() > SMALL && inertia && !self.descent && (large || !weak) {
            return Ok(Minimum::Confirmed);
        }
        let mut starts = self.nearby(x);
        if let (Some(last), Some(endpoint)) = (starts.last_mut(), modes.endpoint) {
            *last = endpoint;
        }
        let descent = probe.descent.is_some();
        if let Some(y) = probe.descent {
            starts.insert(0, y);
        }
        let mut returned = starts.len() == 2;
        let mut solved = false;
        let mut unresolved = false;
        for start in starts {
            if self.remaining() == 0. || self.iterations >= self.limit.iterations {
                returned = false;
                break;
            }
            let trial = self.candidate(p, &start, true)?;
            solved |= trial.status == 0;
            returned &= trial.status == 0;
            let moved = self.moved(x, &trial.primal);
            if probe.incomplete && moved {
                returned &= (target - sign * trial.primal[j]).abs() <= TOL
                    && self.graph.same_nonlinear_inputs(x, &trial.primal)
                    && self.primal(p, &trial.primal).is_ok();
            }
            let leak = if trial.status == 0 {
                self.leak(&trial)?
            } else {
                0.
            };
            let drop = target - (sign * trial.primal[j] + leak);
            if drop > TOL {
                if self.primal(p, &trial.primal).is_ok() {
                    return Ok(Minimum::Better(trial));
                }
            } else if drop + 64. * ulp(target) > TOL && moved {
                unresolved = true;
            }
        }
        if descent || modes.negative {
            return Ok(Minimum::Rejected(
                "nonlinear stationary point has a feasible descent or negative curvature",
            ));
        }
        if unresolved
            || !solved && (weak || !inertia)
            || (probe.incomplete || large && !inertia) && !returned
        {
            return Ok(Minimum::Rejected(
                "inconclusive restarts near nonlinear point",
            ));
        }
        Ok(Minimum::Confirmed)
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
        assert_eq!(at_max["solves"][0]["model_status"], 2, "{at_max}");
        assert_eq!(at_max["state"]["models"]["m"]["results"]["iterusd"], 8.);
        assert!(at_max["solves"][0]["objective"].as_f64().unwrap().abs() <= TOL);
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
