//! Search along weak tangent directions. A positive quadratic direction
//! can bend into a flat one, so straight-line probes alone miss saddles.
use super::geometry::{Modes, add_to, dot};
use super::restore::{Care, Path};
use super::{Candidate, Diagnostic, Face, Primal, Problem, Result, System, TOL, ulp};
use opengams_native::dense;

#[derive(Default)]
pub(super) struct Probe {
    pub descent: Option<Vec<f64>>,
    pub incomplete: bool,
    /// The way back to the equations failed in some direction.
    stuck: bool,
}

fn mix(directions: &[Vec<f64>], weights: impl Iterator<Item = f64>) -> Vec<f64> {
    let mut v = vec![0.; directions.first().map_or(0, Vec::len)];
    for (d, c) in directions.iter().zip(weights) {
        add_to(&mut v, d, c);
    }
    v
}

fn pairs(flat: &[Vec<f64>], output: &mut Vec<Vec<f64>>) {
    if flat.len() > 32 {
        return;
    }
    let mut combine = |a: &[f64], b: &[f64], u: f64, v: f64| {
        output.push(a.iter().zip(b).map(|(x, y)| u * x + v * y).collect())
    };
    for (i, d) in flat.iter().enumerate() {
        for other in &flat[..i] {
            if flat.len() > 2 {
                combine(d, other, 1., 1.);
            }
            combine(d, other, 1., -1.);
        }
    }
    if flat.len() <= 3 {
        for (i, d) in flat.iter().enumerate() {
            if d.len() > 50 {
                break;
            }
            for other in &flat[..i] {
                for degree in (5..180).step_by(5).filter(|k| k % 45 != 0) {
                    let (s, c) = (degree as f64).to_radians().sin_cos();
                    combine(d, other, c, s);
                }
            }
        }
    }
}

impl System {
    /// The off-diagonal change of curvature in a mixed direction
    /// identifies interactions that can be invisible in every pair.
    fn mixed_modes(
        &mut self,
        c: &Candidate,
        face: &Face,
        flat: &[Vec<f64>],
        d: &[f64],
        out: &mut Vec<Vec<f64>>,
    ) -> Result<()> {
        let mut y = c.primal.clone();
        add_to(&mut y, d, 0.01);
        let here = self.hessian(&c.primal, &c.multipliers, &face.pinned)?;
        let there = self.hessian(&y, &c.multipliers, &face.pinned)?;
        let k = flat.len();
        let mut h = vec![0.; k * k];
        let mut tmp = vec![0.; d.len()];
        for (i, v) in flat.iter().enumerate() {
            tmp.fill(0.);
            for ((&[a, b], &l), &r) in self.problem.hessian.iter().zip(&here).zip(&there) {
                let (a, b) = (a as usize, b as usize);
                tmp[a] += (r - l) * v[b];
                if a != b {
                    tmp[b] += (r - l) * v[a];
                }
            }
            for (j, u) in flat[..i].iter().enumerate() {
                let entry = dot(u, &tmp);
                h[i * k + j] = entry;
                h[j * k + i] = entry;
            }
        }
        if h.iter().any(|&v| v != 0.) {
            let b = dense::symmetric(h, k).map_err(|why| self.dense(why))?;
            let first = &b.vectors[..k];
            out.push(mix(flat, first.iter().copied()));
            out.push(mix(
                flat,
                first.iter().map(|&v| if v == 0. { 0. } else { v.signum() }),
            ));
        }
        Ok(())
    }

    fn bend(&mut self, c: &Candidate, at: &Primal, modes: &Modes, d: &[f64]) -> Result<Vec<f64>> {
        let mut bend = vec![0.; d.len()];
        if modes.positive.is_empty() {
            return Ok(bend);
        }
        let step = 1e-3;
        let mut jac = |side: f64| {
            let mut y = c.primal.clone();
            add_to(&mut y, d, step * side);
            let mut g = vec![0.; at.jac.len()];
            if !self.graph.jacobian(&y, &mut g) || !g.iter().all(|v| v.is_finite()) {
                return Err(Diagnostic::gap(
                    self.line,
                    "undefined Jacobian while checking a flat direction",
                ));
            }
            Ok(g)
        };
        let (plus, minus) = (jac(1.)?, jac(-1.)?);
        let mut delta = vec![0.; d.len()];
        for (k, &[i, j]) in self.problem.jacobian.iter().enumerate() {
            delta[j as usize] += (plus[k] + minus[k] - 2. * at.jac[k]) * c.multipliers[i as usize];
        }
        for m in &modes.positive {
            let w = -dot(&m.vector, &delta) / (2. * step * step * m.value);
            add_to(&mut bend, &m.vector, w);
        }
        if bend.iter().any(|v| !v.is_finite()) {
            return Err(Diagnostic::gap(self.line, "non-finite tangent correction"));
        }
        Ok(bend)
    }

    /// Where the way back to the equations fails, a second round takes more
    /// care. It can refute the point, but never helps to confirm it.
    pub(super) fn probe(
        &mut self,
        p: &Problem,
        c: &Candidate,
        at: &Primal,
        face: &Face,
        modes: &Modes,
    ) -> Result<Probe> {
        let mut probe = self.probe_with(p, c, at, face, modes, Care::Ordinary)?;
        if probe.stuck && probe.descent.is_none() {
            let again = self.probe_with(p, c, at, face, modes, Care::Parallel);
            probe.descent = again.ok().and_then(|found| found.descent);
            self.time_left()?;
        }
        if probe.descent.is_none()
            && let Some(face) = self.in_units_of_rows(at, face)
        {
            let mut found = self.probe_with(p, c, at, &face, modes, Care::Ordinary);
            // A price that is wrong by 1 per million of a column looks small,
            // but can hide a curvature. So the directions that seem to lead
            // up are followed as well, as far as they gain a clear amount.
            if !matches!(
                &found,
                Ok(Probe {
                    descent: Some(_),
                    ..
                })
            ) && modes.positive.len() <= 32
            {
                let upward = Modes {
                    flat: modes.positive.iter().map(|m| m.vector.clone()).collect(),
                    lenient: true,
                    ..Default::default()
                };
                found = self.probe_with(p, c, at, &face, &upward, Care::Ordinary);
                if let (Ok(probe), Some((j, sign))) = (&mut found, self.problem.objective) {
                    let start = sign * c.primal[j];
                    probe
                        .descent
                        .take_if(|y| start - sign * y[j] <= 1e-6 * start.abs().max(1.));
                }
            }
            probe.descent = found.ok().and_then(|found| found.descent);
            self.time_left()?;
        }
        Ok(probe)
    }

    /// A free column at 0 does not show its unit. In `y/1e6 =e= sqr(x)` a
    /// step of 1 is nothing for `y`, so the way back to the equations would
    /// move `x`, and undo the step that is tried. There the row shows the unit.
    fn in_units_of_rows(&self, at: &Primal, face: &Face) -> Option<Face> {
        let p = &self.problem;
        let mut slope = vec![0_f64; face.scale.len()];
        for (&[_, j], v) in p.jacobian.iter().zip(&at.jac) {
            slope[j as usize] = slope[j as usize].max(v.abs());
        }
        let mut scale = face.scale.clone();
        let mut changed = false;
        for (j, unit) in scale.iter_mut().enumerate() {
            let free = !p.lower[j].is_finite() || !p.upper[j].is_finite();
            if free && slope[j] > 0. && *unit * slope[j] < 1e-2 {
                *unit = (1. / slope[j]).min(1e12);
                changed = true;
            }
        }
        changed.then(|| Face {
            scale,
            ..face.clone()
        })
    }

    fn probe_with(
        &mut self,
        p: &Problem,
        c: &Candidate,
        at: &Primal,
        face: &Face,
        modes: &Modes,
        care: Care,
    ) -> Result<Probe> {
        let flat = &modes.flat;
        if flat.is_empty() {
            return Ok(Probe::default());
        }
        let mut sample = Vec::new();
        if !modes.sampled && flat.len() >= 2 {
            sample.push(mix(flat, std::iter::repeat(1.)));
        }
        if !modes.sampled && flat.len() > 2 {
            let dir = mix(flat, (0..flat.len()).map(|i| (i as f64).cos()));
            sample.push(dir.clone());
            if flat.len() <= 32 {
                self.mixed_modes(c, face, flat, &dir, &mut sample)?;
            }
        }
        let mut combinations = Vec::new();
        if !modes.sampled {
            pairs(flat, &mut combinations);
        }
        let mut result = Probe {
            incomplete: flat.len() > 32,
            ..Default::default()
        };
        let explicit = self.explicit_objective(at);
        let (j, sign) = self
            .problem
            .objective
            .ok_or_else(|| Diagnostic::gap(self.line, "no objective for descent check"))?;
        let x = &c.primal;
        let start = sign * x[j];
        let allowance = self.leak(c)?
            + at.values
                .iter()
                .zip(&c.multipliers)
                .zip(&face.equal)
                .filter_map(|((&v, &m), &e)| e.then_some((v * m).abs()))
                .sum::<f64>();
        let gain = TOL + if modes.lenient { allowance } else { 0. };
        let noise = 1e-9_f64.max(2. * ulp(start));
        // Beside a large objective a small gain does not count for all callers.
        // The way down goes on until it does.
        let clear = TOL * start.abs().max(1.);
        let paths = face.paths();
        for d in sample.iter().chain(flat).chain(&combinations) {
            self.time_left()?;
            let bend = self.bend(c, at, modes, d)?;
            for side in [1., -1.] {
                let mut complete = false;
                for path in &paths {
                    let attempt = |s: &mut System, step: f64, path: &Path<'_>| {
                        let mut y = x.clone();
                        add_to(&mut y, d, step);
                        add_to(&mut y, &bend, step * step);
                        s.restore(y, face, path, explicit, c, care)
                    };
                    let mut previous = start + allowance;
                    let mut valley = None;
                    let mut best = None;
                    for power in -20..=20 {
                        let Some(y) = attempt(self, side * 2f64.powi(power), path)? else {
                            break;
                        };
                        let value = sign * y[j];
                        // Beside a saddle a small rise may come first.
                        if value > previous + noise && !(modes.lower && power < -3) {
                            complete |= power > -20;
                            if best.is_none() && previous < start {
                                valley = Some(power);
                            }
                            break;
                        }
                        if value < previous && start - value > gain && self.primal(p, &y).is_ok() {
                            best = Some(y.clone());
                        }
                        previous = previous.min(value);
                        if power == 20
                            || power >= 4
                                && (best.is_some() && start - value > clear
                                    || x.iter().zip(&y).all(|(a, b)| (a - b).abs() < 1e-12))
                        {
                            complete = true;
                            break;
                        }
                    }
                    if let Some(power) = valley {
                        for i in 1..16 {
                            let step = side * 2f64.powf(power as f64 - i as f64 / 8.);
                            if let Some(y) = attempt(self, step, path)?
                                && start - sign * y[j] > gain
                                && self.primal(p, &y).is_ok()
                            {
                                best = Some(y);
                                break;
                            }
                        }
                    }
                    if best.is_some() {
                        result.descent = best;
                        return Ok(result);
                    }
                }
                result.stuck |= !complete;
                result.incomplete |= !complete;
            }
        }
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn small_flat_subspace_samples_intermediate_angles() {
        let flat = vec![vec![1., 0.], vec![0., 1.]];
        let mut out = Vec::new();
        pairs(&flat, &mut out);
        assert_eq!(out.len(), 33);
        assert_eq!(out[0], [-1., 1.]);
        assert!(out[1..].iter().all(|v| (dot(v, v) - 1.).abs() < 1e-14));
    }

    /// Model status, solve status and objective.
    fn solved(source: &str) -> (i64, i64, f64) {
        let result = crate::run(&crate::Job {
            source: source.into(),
            options: Default::default(),
        });
        let solve = &result["solves"][0];
        (
            solve["model_status"].as_i64().unwrap(),
            solve["solve_status"].as_i64().unwrap(),
            solve["objective"].as_f64().unwrap_or(0.),
        )
    }

    #[test]
    fn a_column_at_zero_in_large_units_does_not_hide_a_descent() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        // The slopes of y vanish at 0, where its unit cannot be seen.
        for (solver, unit) in [("auglag", "1e6"), ("ipopt", "1e6"), ("auglag", "1")] {
            let (model, solve, z) = solved(&format!(
                "variables z,a,b,y; equations o,e;
                 o.. z=e=1000*(-0.04*power(y/{unit},3)+3*sqr(a/{unit})-3*(y/{unit})*(b/{unit}));
                 e.. y/{unit}=e=0.8*(b/{unit})*(a/{unit})+sqr(b/{unit});
                 a.lo=-{unit}; a.up=2*{unit}; a.l=0.5*{unit}; b.lo=-{unit}; b.up=2*{unit}; b.l=0;
                 y.up=0.5*{unit}; option nlp={solver}; model m/all/; solve m using nlp min z;"
            ));
            assert!(
                (model, solve) != (2, 1) || z < -1000.,
                "{solver} {unit}: {z}"
            );
        }
        let (model, solve, z) = solved(
            "variables z,a,b,y; equations o,e;
             o.. z=e=5*power(a/1e6,3)+0.9*power(y/1e6,3)+5.7*sqr(y/1e6)-(a/1e6)*(y/1e6)/3;
             e.. y/1e6=e=-0.03*(a/1e6)*(b/1e6)+0.02*sqr(b/1e6)+8/3*power(a/1e6,3);
             a.lo=-1e6; a.up=2e6; a.l=3e5; b.lo=-1e6; b.up=2e6; b.l=3e5;
             option nlp=ipopt; model m/all/; solve m using nlp min z;",
        );
        assert!((model, solve) != (2, 1) || z < -0.3, "{z}");
    }

    #[test]
    fn a_small_gain_beside_a_large_objective_is_followed() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        let (model, solve, z) = solved(
            "variables z,a,b,c,y; equations o,e;
             o.. z=e=1000+1e6*(power(y/1000,3)+9*(b/0.001)*(a/1e6)+0.6*power(y/1000,4));
             e.. y/1000=e=-6*(b/0.001)*c-4/3*power(a/1e6,3)-b/0.001;
             a.lo=-1e6; a.up=2e6; a.l=3e5; b.lo=-0.001; b.up=0.002; b.l=5e-4;
             c.lo=-1; c.up=2; c.l=0.5; y.up=500;
             option nlp=auglag; model m/all/; solve m using nlp min z;",
        );
        // At -17,999,000 the cube of y has its inflection.
        assert!((model, solve) != (2, 1) || z < -17_999_900., "{z}");
    }
}
