//! Search along weak tangent directions. A positive quadratic direction
//! can bend into a flat one, so straight-line probes alone miss saddles.
use super::geometry::{Modes, add_to, dot};
use super::restore::{Care, Path};
use super::{Candidate, Diagnostic, Face, Primal, Problem, Result, System, TOL, ulp};
use opengams_native::dense;
use std::f64::consts::SQRT_2;

/// How often a way down may begin at a step that is a million times shorter.
const NEARER: usize = 2;

/// Rounds in which a unit can follow from that of another column.
const UNITS: usize = 3;
/// Common steps of all columns that show how far a row moves.
const PATTERNS: usize = 3;

#[derive(Default)]
pub(super) struct Probe {
    pub descent: Option<Vec<f64>>,
    /// The first point on the way there that is clearly better. A search from
    /// far down can end at another optimum, or nowhere.
    pub near: Option<Vec<f64>>,
    /// Only other units of the columns showed the way.
    pub other_units: bool,
    pub incomplete: bool,
    /// The way back to the equations failed in some direction.
    stuck: bool,
}

impl Probe {
    /// The better points, the nearest first.
    pub fn ways(self) -> impl Iterator<Item = Vec<f64>> {
        self.near.into_iter().chain(self.descent)
    }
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
            if let Ok(again) = again {
                (probe.near, probe.descent) = (again.near, again.descent);
            }
            self.time_left()?;
        }
        if probe.descent.is_none()
            && let Some(face) = self.in_units_of_rows(c, at, face)
        {
            // The steps begin at the length of the direction, so far from the
            // units of these columns they end too early.
            let whole = |v: &[f64]| {
                let parts = v.iter().zip(&face.scale).map(|(v, unit)| (v / unit).abs());
                let most = parts.fold(0., f64::max);
                let length = if most > 0. { 1. / most } else { 1. };
                v.iter().map(|v| v * length).collect()
            };
            let found = self
                .probe_in(p, c, at, &face, modes, |v| v.to_vec())
                .or_else(|| self.probe_in(p, c, at, &face, modes, whole));
            if let Some(found) = found {
                (probe.near, probe.descent) = (found.near, found.descent);
                probe.other_units = true;
            }
            self.time_left()?;
        }
        Ok(probe)
    }

    /// A descent in the units of the rows, along directions of the given length.
    fn probe_in(
        &mut self,
        p: &Problem,
        c: &Candidate,
        at: &Primal,
        face: &Face,
        modes: &Modes,
        length: impl Fn(&[f64]) -> Vec<f64>,
    ) -> Option<Probe> {
        let flat = Modes {
            flat: modes.flat.iter().map(|v| length(v)).collect(),
            ..modes.clone()
        };
        let found = self.probe_with(p, c, at, face, &flat, Care::Ordinary);
        if let Ok(found) = found
            && found.descent.is_some()
        {
            return Some(found);
        }
        // A price that is wrong by 1 per million of a column looks small, but
        // can hide a curvature. So the directions that seem to lead up are
        // followed as well, as far as they gain a clear amount.
        if modes.positive.len() > 32 {
            return None;
        }
        let upward = Modes {
            flat: modes.positive.iter().map(|m| length(&m.vector)).collect(),
            lenient: true,
            // Without mixtures, which would take long.
            sampled: true,
            ..Default::default()
        };
        let found = self.probe_with(p, c, at, face, &upward, Care::Ordinary);
        let (j, sign) = self.problem.objective?;
        let start = sign * c.primal[j];
        let least = 1e-6 * start.abs().max(1.);
        let mut found = found.ok()?;
        let clear = |y: &Vec<f64>| start - sign * y[j] > least;
        found.near = found.near.filter(clear);
        found.descent.as_ref().is_some_and(clear).then_some(found)
    }

    /// A column near 0 does not show its unit, and very wide bounds do not
    /// either. In `y =e= 1e6*sqr(x)` a step of 1 is nothing for `y`, so the way
    /// back to the equations would move `x`, and undo the step that is tried.
    /// The unit is how far `y` has to go when the other columns of its
    /// equation move by theirs, however the equation is written.
    fn in_units_of_rows(&mut self, c: &Candidate, at: &Primal, face: &Face) -> Option<Face> {
        let n = face.scale.len();
        let x = &c.primal;
        let objective = self.problem.objective.map(|(j, _)| j);
        let mut scale = face.scale.clone();
        // The steps of the other columns grow up to their bounds.
        let bounds = self.problem.lower.iter().zip(&self.problem.upper);
        let mut steps: Vec<_> = bounds
            .zip(&scale)
            .map(|((lo, up), unit)| {
                let span = (up - lo) / 2.;
                if span.is_finite() {
                    span.clamp(0., 1e12)
                } else {
                    *unit
                }
            })
            .collect();
        let mut changed = false;
        // A unit can depend on that of another such column.
        for _ in 0..UNITS {
            let mut most = vec![0_f64; n];
            for turn in 0..PATTERNS {
                let part = |j: usize| {
                    let angle = (turn * n + j + 1) as f64 * SQRT_2;
                    angle.sin().signum() * (0.5 + 0.5 * angle.fract())
                };
                let mut y: Vec<_> = (0..n).map(|j| x[j] + part(j) * steps[j]).collect();
                self.clip(&mut y);
                let mut slopes = vec![0.; at.jac.len()];
                let Ok(values) = self.residuals(&y) else {
                    continue;
                };
                if !self.graph.jacobian(&y, &mut slopes) {
                    continue;
                }
                for (k, &[i, j]) in self.problem.jacobian.iter().enumerate() {
                    let (i, j, g) = (i as usize, j as usize, at.jac[k]);
                    let linear = g != 0. && (slopes[k] - g).abs() <= 1e-9 * g.abs();
                    if linear && face.equal[i] && !face.pinned[j] && Some(j) != objective {
                        let others = values[i] - at.values[i] - g * (y[j] - x[j]);
                        most[j] = most[j].max((others / g).abs());
                    }
                }
            }
            let mut again = false;
            for (j, (unit, most)) in scale.iter_mut().zip(most).enumerate() {
                let span = self.problem.upper[j] - self.problem.lower[j];
                let wanted = most.min(span / 2.).min(1e12);
                let apart = wanted > 100. * *unit || wanted < 0.01 * *unit;
                if wanted.is_normal() && apart && x[j].abs() <= 0.01 * wanted {
                    *unit = wanted;
                    steps[j] = wanted;
                    again = true;
                }
            }
            if !again {
                break;
            }
            changed = true;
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
        // What the equations still miss is worth this much.
        let owed = |values: &[f64]| {
            let rows = values.iter().zip(&c.multipliers).zip(&face.equal);
            rows.filter_map(|((&v, &m), &e)| e.then_some((v * m).abs()))
                .sum::<f64>()
        };
        let allowance = self.leak(c)? + owed(&at.values);
        let gain = TOL + if modes.lenient { allowance } else { 0. };
        // A gain that the equations still owe is none.
        let better = |s: &mut Self, y: &Vec<f64>| {
            let won = start - sign * y[j] - gain;
            won > 0. && s.residuals(y).is_ok_and(|v| won > owed(&v)) && s.primal(p, y).is_ok()
        };
        let noise = 1e-9_f64.max(2. * ulp(start));
        // Beside a large objective a small gain does not count for all callers.
        // The way down goes on until it does.
        let clear = TOL * start.abs().max(1.);
        let paths = face.paths();
        let bases: Vec<_> = paths
            .iter()
            .map(|path| self.prepare_restore(at, face, path, explicit, care))
            .collect();
        for d in sample.iter().chain(flat).chain(&combinations) {
            self.time_left()?;
            let bend = self.bend(c, at, modes, d)?;
            for side in [1., -1.] {
                let mut complete = false;
                for (path, base) in paths.iter().zip(&bases) {
                    let attempt = |s: &mut System, step: f64, path: &Path<'_>| {
                        let mut y = x.clone();
                        add_to(&mut y, d, step);
                        add_to(&mut y, &bend, step * step);
                        s.restore(y, (face, path, base.as_ref()), explicit, c, care)
                    };
                    let mut previous = start + allowance;
                    let mut valley = None;
                    let mut best = None;
                    let mut near = None;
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
                        if value < previous && better(self, &y) {
                            best = Some(y.clone());
                        }
                        previous = previous.min(value);
                        if power >= 4 && near.is_none() {
                            near.clone_from(&best);
                        }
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
                                && better(self, &y)
                            {
                                best = Some(y);
                                break;
                            }
                        }
                    }
                    // In other units the first step can already lead past a rise.
                    // Then the point is no saddle, at least not on this way.
                    if best.is_some() && !modes.lower {
                        let usual = |(v, x): (&f64, &f64)| v.abs() / x.abs().max(1.);
                        let length = d.iter().zip(x).map(usual).fold(1., f64::max);
                        let mut first = -20 - length.log2().floor().min(60.) as i32;
                        for _ in 0..NEARER {
                            let y = attempt(self, side * 2f64.powi(first), path)?;
                            if y.is_none_or(|y| start - sign * y[j] <= noise) {
                                break;
                            }
                            first -= 20;
                        }
                        let mut previous = start + allowance;
                        for power in first..-20 {
                            let Some(y) = attempt(self, side * 2f64.powi(power), path)? else {
                                continue;
                            };
                            if better(self, &y) {
                                break;
                            }
                            let value = sign * y[j];
                            // What the way back to the equations left is no rise.
                            if value > previous + noise
                                && self
                                    .residuals(&y)
                                    .is_ok_and(|v| value > previous + noise + owed(&v))
                            {
                                best = None;
                                complete = true;
                                break;
                            }
                            previous = previous.min(value);
                        }
                    }
                    if best.is_some() {
                        result.near = near.filter(|near| Some(near) != best.as_ref());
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
    fn the_form_of_an_equation_does_not_hide_a_descent() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        let (model, solve, z) = solved(
            "variables z,a,b,y; equations o,e;
             o.. z=e=5*power(a/1e6,3)+0.9*power(y/1e6,3)+5.7*sqr(y/1e6)-(a/1e6)*(y/1e6)/3;
             e.. y=e=1e6*(-0.03*(a/1e6)*(b/1e6)+0.02*sqr(b/1e6)+8/3*power(a/1e6,3));
             a.lo=-1e6; a.up=2e6; a.l=3e5; b.lo=-1e6; b.up=2e6; b.l=3e5;
             option nlp=ipopt; model m/all/; solve m using nlp min z;",
        );
        assert!((model, solve) != (2, 1) || z < -0.3, "{z}");
        // The bounds say more about the unit of x than its level of 0.
        for row in ["y/1e9 =e= sqr(x/1e9)", "y =e= 1e9*sqr(x/1e9)"] {
            let (model, solve, z) = solved(&format!(
                "variables z,x,y; equations o,e;
                 o.. z =e= (y/1e9)*(x/1e9); e.. {row};
                 x.lo=-1e9; x.up=2e9; option nlp=auglag;
                 model m/all/; solve m using nlp min z;"
            ));
            assert!((model, solve) != (2, 1) || z < -0.99, "{row}: {z}");
        }
    }

    #[test]
    fn a_step_in_large_units_does_not_jump_over_a_rise() {
        // The bounds of y say that x could go far. Beside the minimum at
        // 0.366 the objective rises by 0.35, and then falls without end.
        let (model, solve, z) = solved(
            "variables z,x,y; equations o,e;
             o.. z =e= 3*sqr(x) - 2*x - power(x,4); e.. y =e= 1e-6*x;
             x.l=0.3; y.lo=-1e12; y.up=1e12;
             model m/all/; solve m using nlp min z;",
        );
        // The built-in solver goes down that way at once, and claims nothing.
        let open = (model, solve) == (6, 4) && !opengams_native::nonlinear::available();
        let right = (model, solve) == (2, 1) && (z + 0.348076211).abs() < 1e-8;
        assert!(right || open, "{model} {solve} {z}");
        // In units of 1e-6 that first step is as long as the range of a column.
        let (model, solve, z) = solved(
            "variables z,a,b,c,y; equations o,e,g,h;
             o.. z =e= 7/3*power(a/1e-6,3) + (c/1e-6)*(y/1e-6)*(b/1e-6)
                     + (y/1e-6)*(a/1e-6) + 2*sqr(b/1e-6) + 0.5*sqr(c/1e-6)
                     + 0.5*sqr(a/1e-6) + 0.5*(y/1e-6);
             e.. y/1e-6 =e= 2*sqr(a/1e-6) + 7*(c/1e-6)*(b/1e-6)*(a/1e-6);
             g.. 0.8*(y/1e-6)*(b/1e-6) - 9*sqr(y/1e-6) =l= 0;
             h.. -0.08*(c/1e-6) =l= 0.5;
             a.lo=-1e-6; b.lo=-1e-3; b.up=1e-3; c.lo=-1e-6; a.l=0; b.l=0; c.l=0;
             option nlp=auglag; model m/all/; solve m using nlp min z;",
        );
        assert!((model, solve) == (2, 1) && z.abs() < 1e-8, "{z}");
    }

    #[test]
    fn a_gain_that_an_equation_owes_is_none() {
        // At a price of 3e7 a miss of 6e-14 in e is worth 2e-6.
        let (model, solve, z) = solved(
            "variables z,a,b,c,y; equations o,e;
             o.. z =e= -0.04*(b/1e-7)*(a/1e-7) + 0.5*sqr(a/1e-7) + sqr(b/1e-7) + 3*(y/1e-7);
             e.. y/1e-7 =e= 0.05*power(c/1e-7,3) - 0.09*sqr(b/1e-7);
             a.lo=-1e-7; a.up=2e-7; c.lo=-1e-7; y.up=2e-7;
             model m/all/; solve m using nlp min z;",
        );
        assert!((model, solve) == (2, 1) && (z + 0.15).abs() < 1e-6, "{z}");
    }

    #[test]
    fn a_missing_price_does_not_hide_a_saddle() {
        // The price of e is 2e-6, and then x bends down.
        for (more, bounds) in [("", ""), ("- x*w", "w.lo=-1000; w.up=1000;")] {
            let (model, solve, z) = solved(&format!(
                "variables z,x,w,y; equations o,e;
                 o.. z =e= 2*sqr(x) + sqr(w) - 2*y/1e6 {more};
                 e.. y =e= 1e6*(5*sqr(x) - 3*sqr(w)); {bounds}
                 option nlp=auglag; model m/all/; solve m using nlp min z;"
            ));
            assert!((model, solve) != (2, 1), "{more}: {z}");
        }
    }

    #[test]
    fn the_nearest_better_point_is_tried_first() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        // From the point far down the search does not come back to a minimum.
        for (source, best) in [
            (
                "variables z,x0,x1,y0;
                 equations o,ey0;
                 o..z=e=0+1.0*((-1.6666666666666667)*(y0/1000000.0)*(x1/1.0)+(2.0)*power(y0/1000000.0,2)+(-0.02)*power(x1/1.0,3));
                 ey0..y0/1000000.0=e=(0.6666666666666666)*power(x0/1.0,3);
                 x0.lo=-1.0;
                 x0.up=2.0;
                 x1.lo=-1000.0;
                 x1.up=1000.0;
                 y0.up=2000000.0;
                 x0.l=0.0;
                 x1.l=0.0;
                 option reslim=3;
                 model m/all/;
                 solve m using nlp min z;",
                -20003325.3,
            ),
            (
                "variables z,x0,x1,y0,y1;
                 equations o,ey0,ey1;
                 o..z=e=0+1.0*((1.0)*power(y1/1000.0,4)+(1.0)*(x1/1000.0)*(y1/1000.0)+(-0.9)*power(y1/1000.0,3)+(-2.0)*(y1/1000.0));
                 ey0..y0=e=1000000.0*((1.3333333333333333)*(x1/1000.0)*(x0/0.001));
                 ey1..y1=e=1000.0*((-0.3)*(x1/1000.0)*(x0/0.001)+(-0.6)*(x0/0.001)*(y0/1000000.0)*(x1/1000.0)+(0.01)*(x0/0.001)*(y0/1000000.0)*(x1/1000.0));
                 x1.lo=-1000.0;
                 x1.up=2000.0;
                 y0.up=500000.0;
                 x0.l=0.0;
                 x1.l=0.0;
                 option reslim=3;
                 model m/all/;
                 solve m using nlp min z;",
                -0.0858254735,
            ),
        ] {
            let (model, solve, z) = solved(source);
            assert_eq!((model, solve), (2, 1), "{z}");
            assert!((z - best).abs() < 1e-7 * best.abs(), "{z}");
        }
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
