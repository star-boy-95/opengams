//! Whether other solutions meet at a point that the equations seem to
//! determine. An optimum confirmed there by its slopes would be wrong. Only
//! a proof that the equations alone hold the point in place keeps it.
//!
//! For the proof take a small box around the point, and outward bounds [C - D, C + D]
//! of the Jacobian of the equations over that box. Between two points y
//! and z of the box each equation has a mean slope within these bounds.
//! So F(y) - F(z) = J (y - z) for one J of them. If no such J has a null
//! direction, two points of the box cannot both solve the equations. A
//! solution is then the only feasible point of the box, and a minimum of
//! every objective there. No curvature and no multiplier matters.
//!
//! No J has one if the smallest singular value of C exceeds the norm of
//! D. That holds if [d I, C'; C, I] has one negative eigenvalue for each
//! column, for a d above the square of that norm. The matrix is sparse,
//! and redundant equations only add rows.
//!
//! A point close to a solution is not one. Where solutions meet, as in
//! x*y =e= 0 at the origin, the slopes vanish only at the origin itself,
//! and a box that misses it looks regular. So a few Newton steps from
//! the point have to end well inside a box.
use super::{Candidate, Face, LARGE, Primal, System, TIME, TOL, signs};

/// Half the width of the box relative to the columns. Beside a column of
/// thousands, or one of 1e-6, the slopes change too much over a wide one.
const REACH: [f64; 3] = [1e-6, 1e-8, 1e-10];
/// The part of the box that may lie between the point and a solution.
const NEAR: f64 = 0.1;
/// A joint step of the columns that moves the equations by less than this
/// part can lead to a point where solutions meet. With x*y within the
/// tolerance of zero, x and y can be as large as its root.
const WEAK: f64 = 2e-3;
/// The length of such a step, relative to the columns, and the longer ones
/// where it changes too little. The unit of a column at zero is not known:
/// counted in single dollars, x*y/1e8 =e= 0 looks linear for a long way.
const ALONG: [f64; 5] = [1e-2, 1., 1e2, 1e4, 1e6];
/// A length that also stays in the domain of log beside a small value.
const SHORT: f64 = 1e-4;
/// The rows show their curvature if they leave their slopes by this part.
/// Where solutions meet, a point within the tolerance is so close that the
/// curvature of such a step exceeds the change that the slopes tell.
const SEEN: f64 = TOL;
/// Curvature below this part of that change does not undo it.
const SMALL: f64 = 0.1;
/// Newton steps that take the curvature back end here.
const BACK: f64 = 1e-10;
/// The unit of a column near zero, if its equations do not tell more.
const UNIT: f64 = 1e-3;
/// A joint step of the columns, relative to their units, counts as free
/// if it moves no equation by more than this part of its terms.
const FLAT: f64 = TOL;

/// What the rows do along a joint step that their slopes leave free.
#[derive(Clone, Copy, PartialEq)]
enum Way {
    /// They have no value there.
    Undefined,
    /// They seem linear so far, which tells nothing about a longer step.
    Straight,
    /// A correction in the other columns takes their curvature back.
    Open,
    /// None does, but the change that the slopes tell remains.
    Steep,
    /// None does.
    Closed,
}

/// A power of two does not round what it scales.
fn power_of_two(v: f64) -> f64 {
    v.log2().floor().exp2()
}

fn unit(v: f64, least: f64) -> f64 {
    let size = v.abs().max(least);
    power_of_two(if size > 0. { size } else { UNIT })
}

/// The last answer of `is_isolated`.
#[derive(Clone)]
pub(crate) struct Held {
    point: Vec<f64>,
    /// The first column that has to agree.
    first: usize,
    /// Half the width of the box of the proof. Zero if there is none.
    reach: f64,
    /// The least unit in that box.
    least: f64,
    /// The slopes at the point leave no direction either.
    determined: bool,
}

impl Held {
    pub(in crate::nonlinear) fn proves(&self) -> bool {
        self.reach > 0.
    }

    /// The proof for the same equations with the objective in other units.
    /// Those change only if one equation alone sets the first column, and
    /// linearly. Then the other columns decide.
    pub(in crate::nonlinear) fn in_other_units(self) -> Option<Self> {
        self.proves().then_some(Self { first: 1, ..self })
    }

    /// None if the answer says nothing about this point. A proof covers the
    /// points close to its own one.
    fn answer(&self, x: &[f64]) -> Option<bool> {
        let mut pairs = self.point.iter().zip(x).skip(self.first);
        let same = pairs.all(|(a, b)| (a - b).abs() <= NEAR * self.reach * unit(*a, self.least));
        same.then_some(self.proves())
    }
}

impl System {
    /// Whether other solutions can meet at the candidate, although there are
    /// enough equations to determine every column.
    pub(super) fn may_meet(&mut self, c: &Candidate, at: &Primal) -> bool {
        let face = self.face(c, at);
        let equations = face.equal.iter().filter(|&&e| e).count();
        let columns = face.fixed.iter().filter(|&&f| !f).count();
        // With a proof there is no need to ask what the slopes tell.
        let proven = self.held.as_ref().and_then(|h| h.answer(&c.primal));
        equations >= columns
            && proven != Some(true)
            && !(self.slopes_describe(&c.primal, at, &face)
                && self.slopes_decide(&c.primal, at, &face))
            && !self.is_isolated(c, &face)
    }

    /// Without an answer the earlier checks decide, and the solve says so.
    fn slopes_decide(&mut self, x: &[f64], at: &Primal, face: &Face) -> bool {
        let answer = self.slopes_determine(x, at, face);
        if answer.is_none() {
            let late = self.remaining() <= 0.;
            self.unchecked = Some(if late { TIME } else { LARGE });
        }
        answer.unwrap_or(true)
    }

    /// Do the slopes at the point tell every joint step that the equations
    /// allow? The name s in s =e= x*y hides from its row that the slopes of
    /// x*y vanish. After a step that they leave free, the rows must change
    /// as the slopes tell, up to a correction in the other columns. Where
    /// solutions meet, no correction takes the product back. None if a matrix
    /// is too large to decompose, or the time is over.
    fn slopes_determine(&mut self, x: &[f64], at: &Primal, face: &Face) -> Option<bool> {
        let mut free = Vec::new();
        let mut columns = vec![None; x.len()];
        for (j, column) in columns.iter_mut().enumerate() {
            if !face.fixed[j] {
                *column = Some(free.len());
                free.push(j);
            }
        }
        let (n, m) = (free.len(), at.values.len());
        let size = |j: usize| x[j].abs().max(1.);
        let mut slopes = Vec::new();
        let mut largest = vec![0f64; m];
        for (&[i, j], &g) in self.problem.jacobian.iter().zip(&at.jac) {
            let (i, j) = (i as usize, j as usize);
            if let Some(k) = columns[j].filter(|_| face.equal[i] && g != 0.) {
                largest[i] = largest[i].max(g.abs() * size(j));
                slopes.push((i, k, g * size(j)));
            }
        }
        // A row that a whole step moves by less than its tolerance, as
        // power(x*y,3) near the origin, is as weak as its slopes.
        for size in largest.iter_mut().filter(|size| **size > 0.) {
            *size = size.max(TOL);
        }
        for (i, _, g) in &mut slopes {
            *g /= largest[*i];
        }
        let factor = |own: f64| {
            let diagonal = (0..n + m).map(move |i| (i, i, if i < n { WEAK * WEAK } else { own }));
            let slopes = slopes.iter().map(|&(i, k, g)| (n + i, k, g));
            self.factor(n + m, slopes.chain(diagonal))
        };
        if factor(1.)?.negative == n {
            return Some(true);
        }
        let back = factor(-1.)?;
        // The columns that take a change of the rows back, as far as the
        // slopes are not weak.
        let back = |rows: &[f64]| {
            let mut v = vec![0.; n];
            v.extend_from_slice(rows);
            let mut v = back.solve(v);
            v.truncate(n);
            v
        };
        let mut step: Vec<_> = signs(n).collect();
        let mut change = vec![0.; m];
        for &(i, k, g) in &slopes {
            change[i] += g * step[k];
        }
        for (s, b) in step.iter_mut().zip(back(&change)) {
            *s -= b;
        }
        let mut told = vec![0.; m];
        for &(i, k, g) in &slopes {
            told[i] += g * step[k];
        }
        let longest = step.iter().fold(0f64, |a, v| a.max(v.abs()));
        let mut follow = |length: f64| {
            let mut y = x.to_vec();
            for (&j, s) in free.iter().zip(&step) {
                y[j] += length * s / longest * size(j);
            }
            let mut steep = false;
            for round in 0..12 {
                let Ok(near) = self.residuals(&y) else {
                    // A correction that runs off to infinity is none.
                    return if round == 0 {
                        Way::Undefined
                    } else {
                        Way::Closed
                    };
                };
                let gap: Vec<_> = (0..m)
                    .map(|i| {
                        if largest[i] > 0. {
                            (near[i] - at.values[i]) / largest[i] - told[i] * length / longest
                        } else {
                            0.
                        }
                    })
                    .collect();
                let within = |limit: f64| gap.iter().all(|g| g.abs() <= limit);
                steep = gap
                    .iter()
                    .zip(&told)
                    .all(|(g, t)| g.abs() <= BACK + SMALL * (t * length / longest).abs());
                if round == 0 && within(SEEN) {
                    return Way::Straight;
                }
                if within(BACK) {
                    // Not back at the point itself.
                    let far = |j: usize| (y[j] - x[j]).abs() > 0.5 * length.abs() * size(j);
                    return if free.iter().any(|&j| far(j)) {
                        Way::Open
                    } else {
                        Way::Closed
                    };
                }
                for (&j, b) in free.iter().zip(back(&gap)) {
                    y[j] -= b * size(j);
                }
            }
            if steep { Way::Steep } else { Way::Closed }
        };
        let mut both = |length: f64| [follow(length), follow(-length)];
        for length in ALONG {
            let ways = both(length);
            if ways.contains(&Way::Open) || ways.contains(&Way::Steep) {
                return Some(true);
            }
            if ways.contains(&Way::Closed) || ways == [Way::Undefined; 2] {
                if length > ALONG[0] {
                    return Some(ways == [Way::Undefined; 2]);
                }
                let short = both(SHORT);
                return Some(
                    short.contains(&Way::Open)
                        || ways == [Way::Undefined; 2] && short.contains(&Way::Straight),
                );
            }
        }
        Some(true)
    }

    /// Whether the equations alone hold the candidate in place, so that it
    /// has no tangent direction. False only means that this is not proven.
    pub(super) fn is_determined(&mut self, c: &Candidate, at: &Primal, face: &Face) -> bool {
        let held = self.held.as_ref();
        if held.is_some_and(|h| h.determined && h.answer(&c.primal) == Some(true)) {
            return true;
        }
        let determined = self.leaves_no_direction(at, face) && self.is_isolated(c, face);
        if let Some(held) = self.held.as_mut().filter(|_| determined) {
            held.determined = true;
        }
        determined
    }

    /// The question of the dense check, whether the slopes have full rank
    /// up to its cutoff, for a sparse matrix. The smallest singular value
    /// of C exceeds the root of d if [d I, C'; C, I] has one negative
    /// eigenvalue for each column.
    fn leaves_no_direction(&self, at: &Primal, face: &Face) -> bool {
        let (mut columns, mut n) = (vec![None; face.fixed.len()], 0);
        for (column, _) in columns.iter_mut().zip(&face.fixed).filter(|(_, f)| !**f) {
            *column = Some(n);
            n += 1;
        }
        let m = at.values.len();
        if face.equal.iter().filter(|&&e| e).count() < n {
            return false;
        }
        let mut largest = vec![0f64; m];
        let mut slopes = Vec::new();
        for (&[i, j], &g) in self.problem.jacobian.iter().zip(&at.jac) {
            let (i, j) = (i as usize, j as usize);
            if let Some(k) = columns[j].filter(|_| face.equal[i] && g != 0.) {
                let g = g * face.scale[j];
                largest[i] = largest[i].max(g.abs());
                slopes.push((i, k, g));
            }
        }
        let (mut across, mut down) = (vec![0f64; m], vec![0f64; n]);
        for (i, k, g) in &mut slopes {
            *g /= largest[*i];
            across[*i] += g.abs();
            down[*k] += g.abs();
        }
        let most = |v: &[f64]| v.iter().copied().fold(0., f64::max);
        // The dense cutoff is the root of this, with the exact norm.
        let cutoff = f64::EPSILON * m.max(face.fixed.len()) as f64 * most(&across) * most(&down);
        let mut margin = 4. * cutoff;
        // A larger margin asks for more, so it may cover the rounding.
        for _ in 0..2 {
            let diagonal = (0..n + m).map(|i| (i, i, if i < n { margin } else { 1. }));
            let slopes = slopes.iter().map(|&(i, k, g)| (n + i, k, g));
            let entries = slopes.chain(diagonal);
            let Some(f) = self.factor(n + m, entries) else {
                return false;
            };
            let error = most(&f.error);
            if f.negative != n {
                return false;
            }
            if error < 0.25 && (margin - error) * (1. - error) > cutoff {
                return true;
            }
            margin = margin.max(8. * error);
        }
        false
    }

    /// Whether the equations leave no other point near the candidate.
    /// False only means that this proof does not apply.
    pub(super) fn is_isolated(&mut self, c: &Candidate, face: &Face) -> bool {
        if let Some(answer) = self.held.as_ref().and_then(|h| h.answer(&c.primal)) {
            return answer;
        }
        // The proof holds for a box of any shape. Where all quantities are
        // tiny, only one in their own units is narrow enough.
        let tiny = c.primal.iter().any(|x| x.abs() < UNIT && *x != 0.);
        let units = [Some(UNIT), tiny.then_some(0.)];
        let mut found = (0., UNIT);
        'units: for least in units.into_iter().flatten() {
            for reach in REACH {
                self.stopped.set(false);
                if self.isolated(c, face, reach, least) {
                    found = (reach, least);
                }
                // The matrix of a smaller box fills up in the same way.
                if found.0 > 0. || self.stopped.get() {
                    break 'units;
                }
            }
        }
        self.held = Some(Held {
            point: c.primal.clone(),
            first: 0,
            reach: found.0,
            least: found.1,
            determined: false,
        });
        found.0 > 0.
    }

    fn isolated(&self, c: &Candidate, face: &Face, reach: f64, least: f64) -> bool {
        let mut x = c.primal.clone();
        // A solver can stop a little before the solution. Beside a place
        // where solutions meet, these steps never become short enough.
        for _ in 0..8 {
            let Some(step) = self.last_step(&x, face, reach, least) else {
                return false;
            };
            if step.iter().all(|d| d.abs() <= NEAR * reach) {
                return true;
            }
            for (j, d) in step.into_iter().enumerate() {
                x[j] -= d * unit(x[j], least);
                if (x[j] - c.primal[j]).abs() > 10. * TOL * c.primal[j].abs().max(1.) {
                    return false;
                }
            }
        }
        false
    }

    /// Do the slopes of the equations describe them around the point?
    /// Where all slopes of a row vanish, as in x*y =e= 0 at the origin,
    /// only rounding makes them independent, and other solutions meet.
    fn slopes_describe(&mut self, x: &[f64], at: &Primal, face: &Face) -> bool {
        [1e-4, -1e-4].into_iter().any(|size| {
            let mut y = x.to_vec();
            for (j, v) in y.iter_mut().enumerate().filter(|(j, _)| !face.fixed[*j]) {
                let part = 0.5 + 0.5 * (0.618 * (j + 1) as f64).fract();
                let d = size * part * v.abs().max(1.);
                // From a bound the way leads inward.
                let inside = self.problem.lower[j] <= *v + d && *v + d <= self.problem.upper[j];
                *v += if inside { d } else { -d };
            }
            // A point without a value tells nothing.
            let Ok(near) = self.residuals(&y) else {
                return true;
            };
            let mut change = vec![0.; near.len()];
            let mut terms = vec![0.; near.len()];
            for (&[i, j], &g) in self.problem.jacobian.iter().zip(&at.jac) {
                let part = g * (y[j as usize] - x[j as usize]);
                change[i as usize] += part;
                terms[i as usize] += part.abs();
            }
            (0..near.len())
                .filter(|&i| face.equal[i])
                .all(|i| (near[i] - at.values[i] - change[i]).abs() <= 0.5 * terms[i])
        })
    }

    /// The Newton step from the point, relative to the units, if no two
    /// points of the box around it solve the equations.
    fn last_step(&self, x: &[f64], face: &Face, reach: f64, least: f64) -> Option<Vec<f64>> {
        let p = &self.problem;
        let units: Vec<_> = x.iter().map(|&v| unit(v, least)).collect();
        let end = |side: f64| -> Vec<f64> {
            (0..x.len())
                .map(|j| {
                    let v = if face.fixed[j] {
                        x[j]
                    } else {
                        x[j] + side * reach * units[j]
                    };
                    v.max(p.lower[j].min(x[j])).min(p.upper[j].max(x[j]))
                })
                .collect()
        };
        let bounds = self.graph.slope_bounds(&end(-1.), &end(1.), &face.equal)?;

        let mut columns = vec![None; x.len()];
        let mut n = 0;
        for (j, column) in columns.iter_mut().enumerate() {
            if !face.fixed[j] {
                *column = Some(n);
                n += 1;
            }
        }
        // Each entry with its row, column, middle and half width.
        let mut entries = Vec::new();
        let mut largest = vec![0f64; face.equal.len()];
        for (&[i, j], &[lo, hi]) in p.jacobian.iter().zip(&bounds) {
            let (i, j) = (i as usize, j as usize);
            if let Some(k) = columns[j].filter(|_| (lo, hi) != (0., 0.)) {
                let middle = lo / 2. + hi / 2.;
                let half = (hi - middle).max(middle - lo).next_up();
                let (middle, half) = (middle * units[j], half * units[j]);
                largest[i] = largest[i].max(middle.abs());
                entries.push((i, k, middle, half));
            }
        }
        // A profit of zero has a weak slope beside a revenue of millions.
        // Its unit is what its equation can tell.
        let mut strongest = vec![0f64; n];
        for &(i, k, middle, _) in &entries {
            if largest[i] > 0. {
                strongest[k] = strongest[k].max(middle.abs() / largest[i]);
            }
        }
        if strongest.contains(&0.) {
            return None;
        }
        let wider: Vec<_> = strongest
            .iter()
            .map(|&s| power_of_two(1. / s).max(1.))
            .collect();
        let mut rows = vec![None; largest.len()];
        let mut m = 0;
        // In (x+1)*(y+1)-x-y =e= 1 rounding can hide the whole residual.
        let values = self.graph.enclosures(x)?;
        let mut residuals = vec![0.; n];
        for ((row, &size), [lo, hi]) in rows.iter_mut().zip(&largest).zip(values) {
            if size > 0. {
                let w = 1. / power_of_two(size);
                *row = Some((n + m, w));
                residuals.push(w * if hi > -lo { hi } else { lo });
                m += 1;
            }
        }
        let (mut across, mut down) = (vec![0f64; m], vec![0f64; n]);
        let mut matrix = Vec::with_capacity(entries.len());
        for (i, k, middle, half) in entries {
            let (middle, half) = (middle * wider[k], half * wider[k]);
            // Without a slope in the middle the row can vanish.
            let Some((i, w)) = rows[i] else {
                continue;
            };
            across[i - n] = (across[i - n] + half * w).next_up();
            down[k] = (down[k] + half * w).next_up();
            matrix.push((i, k, middle * w));
        }
        let most = |v: &[f64]| v.iter().copied().fold(0., f64::max);
        let square = (most(&across) * most(&down)).next_up();
        let needed = square.max(FLAT * FLAT);
        let mut margin = 4. * needed;
        for _ in 0..2 {
            let diagonal = (0..n + m).map(|i| (i, i, if i < n { margin } else { 1. }));
            let entries = matrix.iter().copied().chain(diagonal);
            let f = self.factor(n + m, entries)?;
            if f.negative != n {
                return None;
            }
            // The matrix differs from the product of its factors.
            let error = most(&f.error);
            if error < 0.25 && (margin - error) * (1. - error) > 1.01 * needed {
                // The margin makes this step longer, never shorter.
                let mut step = vec![0.; x.len()];
                let own = f.solve(residuals);
                for (d, &k) in step.iter_mut().zip(&columns) {
                    *d = k.map_or(0., |k| own[k] * wider[k]);
                }
                return Some(step);
            }
            margin = margin.max(8. * error);
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, ast::Solve};

    /// The verdict at the levels that the source gives.
    fn proven(source: &str) -> Option<bool> {
        at_levels(source, |system, c, _, face| system.is_isolated(c, face))
    }

    /// The answer of a check at the levels that the source gives.
    fn at_levels(
        source: &str,
        check: impl Fn(&mut System, &Candidate, &Primal, &Face) -> bool,
    ) -> Option<bool> {
        if !opengams_native::precise::available() {
            return None;
        }
        let job = Job {
            source: format!("{source}; model m/all/;"),
            ..Default::default()
        };
        let input = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&input).unwrap();
        let mut rt = crate::runtime::Runtime::new(&program, &input, &job.options);
        rt.run().unwrap();
        let s = Solve {
            name: "m".into(),
            line: 1,
            kind: "nlp".into(),
            objective: "z".into(),
            maximize: false,
        };
        let (p, _) = crate::generate::generate(&rt, &s).unwrap();
        let mut system = System::new(&p, &s).unwrap();
        let x: Vec<_> = p.cols.iter().map(|v| v.initial).collect();
        let at = system.inspect(&p, &x).ok()??.at;
        let c = Candidate {
            status: 0,
            lower_dual: vec![0.; x.len()],
            upper_dual: vec![0.; x.len()],
            multipliers: vec![0.; at.values.len()],
            primal: x,
            iterations: 1,
            regularization: 0.,
        };
        let face = system.face(&c, &at);
        Some(check(&mut system, &c, &at, &face))
    }

    #[test]
    fn equations_with_independent_slopes_leave_one_point() {
        let two = "variables z,x,y; z.l=1; x.l=1; y.l=2; equations o,a,b,c,d; o.. z=e=x;";
        for rest in [
            // A square system, and one with a redundant equation.
            "a.. x+y=e=3; b.. x*y=e=2; c$none.. x=e=y; d$none.. x=e=y",
            "a.. x+y=e=3; b.. x*y=e=2; c.. sqr(x)+sqr(y)=e=5; d$none.. x=e=y",
            // An inequality can only take points away.
            "a.. x+y=e=3; b.. x**1.5=e=1; c.. exp(x-1)=e=1; d.. x=l=1",
        ] {
            let source = format!("scalar none/0/; {two} {rest}");
            assert_ne!(proven(&source), Some(false), "{rest}");
        }
    }

    #[test]
    fn a_proof_holds_for_the_points_beside_its_own() {
        // Without time no matrix is factored, so only the proof can answer.
        let source = "variables z,x,y; z.l=1; x.l=1; y.l=2; equations o,a,b;
                      o.. z=e=x; a.. x+y=e=3; b.. x*y=e=2";
        for (away, column, units, holds) in [
            (0., 1, false, true),
            (1e-9, 1, false, true),
            (1e-3, 1, false, false),
            (1e-3, 1, true, false),
            (1e3, 0, false, false),
            (1e3, 0, true, true),
        ] {
            let kept = at_levels(source, |system, c, at, face| {
                assert!(system.is_determined(c, at, face));
                system.limit.seconds = 0.;
                if units {
                    system.held = system.held.take().and_then(Held::in_other_units);
                }
                let mut primal = c.primal.clone();
                primal[column] += away;
                let c = Candidate {
                    primal,
                    lower_dual: Vec::new(),
                    upper_dual: Vec::new(),
                    multipliers: Vec::new(),
                    ..*c
                };
                system.is_determined(&c, at, face)
            });
            assert_ne!(kept, Some(!holds), "{away} {column} {units}");
        }
    }

    #[test]
    fn a_proof_says_nothing_about_another_objective_value() {
        // z=0, x=2 is isolated. Through z=1, x=2 leads the line z=3-x.
        let source = "variables z,x; z.l=0; x.l=2; equations a,b;
                      a.. (z+x-3)*z=e=0; b.. (z+x-3)*(x-2)=e=0";
        let found = at_levels(source, |system, c, at, face| {
            assert!(system.is_determined(c, at, face));
            let c = Candidate {
                primal: vec![1., 2.],
                lower_dual: vec![0.; 2],
                upper_dual: vec![0.; 2],
                multipliers: vec![0.; 2],
                ..*c
            };
            system.is_determined(&c, at, face)
        });
        assert_ne!(found, Some(true));
    }

    #[test]
    fn only_equations_that_leave_no_direction_replace_the_curvature() {
        // Each x depends on all the others, as the prices of a CGE model.
        for (rest, determined) in [
            ("b.. y=e=sqr(x('1'))", true),
            // One equation too many that agrees.
            ("b.. y=e=sqr(x('1')); c.. 2*y=e=2*sqr(x('1'))", true),
            // An inequality does not hold y, even with no room left.
            ("b.. y=l=sqr(x('1'))", false),
            // A slope of zero at the solution, and one close to it. The
            // dense check finds a direction in both.
            ("b.. sqr(y-1)=e=0", false),
            ("b.. sqr(y-1)=e=0; y.l=1+1e-7", false),
            // Almost the equation of another column.
            ("b.. (1+1e-9)*x('1')+y=e=2+1e-9; c.. x('1')+y=e=2", true),
            ("b.. x('1')*y=e=y; c.. sqr(x('1'))*y=e=y", false),
        ] {
            let more = if rest.contains("c..") { ",c" } else { "" };
            let source = format!(
                "set i/1*60/; alias(i,j); variables z,y,x(i); equations o,a(i),b{more};
                 x.l(i)=1; y.l=1; o.. z=e=0; a(i).. x(i)=e=sum(j,sqr(x(j)))/240+0.75; {rest}"
            );
            let found = at_levels(&source, |system, c, at, face| {
                system.is_determined(c, at, face)
            });
            assert_eq!(found.unwrap_or(determined), determined, "{rest}");
        }
    }

    #[test]
    fn a_check_of_the_slopes_without_an_answer_is_named() {
        for (seconds, slope, expected) in [
            (60., 1., None),
            (0., 1., Some(TIME)),
            // No matrix with such an entry has factors.
            (60., f64::NAN, Some(LARGE)),
        ] {
            let source = "set i/1*40/; alias(i,j); variables z,x(i); equations o,a(i);
                 x.l(i)=1; o.. z=e=0;
                 a(i).. sum(j,(1+mod(ord(i)*ord(j),7))*(x(j)-1))+400*(x(i)-1)=e=0";
            let same = at_levels(source, |system, c, at, face| {
                system.limit.seconds = seconds;
                let at = Primal {
                    levels: at.levels.clone(),
                    tolerances: at.tolerances.clone(),
                    values: at.values.clone(),
                    jac: at.jac.iter().map(|g| g * slope).collect(),
                    norms: at.norms.clone(),
                };
                system.slopes_decide(&c.primal, &at, face) && system.unchecked == expected
            });
            assert_ne!(same, Some(false), "{seconds} {slope}");
        }
    }

    #[test]
    fn a_profit_of_zero_beside_millions_is_held() {
        for size in ["1e3", "1e6"] {
            let source = format!(
                "variables z,p,q; positive variable g; equations o,a,b,c,d;
                 z.l=2; p.l=2; q.l=3; o.. z=e=p; a.. g=e={size}*p*q-{size}*6;
                 b.. p+q=e=5; c.. p*q=e=6; d.. 2*p+2*q=e=10"
            );
            assert_ne!(proven(&source), Some(false), "{size}");
        }
    }

    #[test]
    fn a_free_direction_is_never_missed() {
        let head = "variables z,x,y; z.l=1; x.l=1; y.l=2; equations o,a,b,c; o.. z=e=x;";
        for rest in [
            // The same line three times: x can grow while y falls.
            "a.. x+y=e=3; b.. 2*x+2*y=e=6; c.. exp(x+y)=e=exp(3)",
            // Almost the same line, by less than a solution may miss it.
            "a.. x+y=e=3; b.. x+(1+1e-9)*y=e=3+2e-9; c.. 3*x+3*y=e=9",
            // Two of the three equations are the same curve.
            "a.. x*y=e=2; b.. log(x)+log(y)=e=log(2); c.. sqr(x*y)=e=4",
            // Only an inequality holds x back.
            "a.. y=e=2; b.. sqr(y)=e=4; c.. x=l=1",
            // No slope at the solution, or one that changes its sign there.
            "a.. sqr(x-1)=e=0; b.. y=e=2; c.. sqr(y)=e=4",
            "a.. power(x-1,3)=e=0; b.. y=e=2; c.. sqr(y)=e=4",
            // The line touches both curves without crossing them.
            "a.. sqr(2*x)+sqr(y)=e=8; b.. 2*x+y=e=4; c.. 2*x*y=e=4",
            // No derivative at the point, or no bound of it.
            "a.. abs(x-1)=e=0; b.. y=e=2; c.. sqr(y)=e=4",
            "a.. sqrt(x-1)=e=0; b.. y=e=2; c.. sqr(y)=e=4",
        ] {
            assert_ne!(proven(&format!("{head} {rest}")), Some(true), "{rest}");
        }
    }

    #[test]
    fn a_point_where_solutions_meet_is_not_proven() {
        // Any one of the three can leave zero alone.
        let rows = [
            ("x*y=e=0", "x*w=e=0", "y*w=e=0"),
            (
                "(x+1)*(y+1)-x-y=e=1",
                "(x+1)*(w+1)-x-w=e=1",
                "log(1+y*w)=e=0",
            ),
        ];
        // The product can also have a name of its own.
        let named = "variables u,v; equations d,e; u.l=2*sqr(x.l); v.l=0.7*sqr(x.l);
                     d.. u=e=x*y; e.. v=e=x*w";
        for (a, b, c) in rows.into_iter().chain([("u=e=0", "v=e=0", "y*w=e=0")]) {
            let more = if a.starts_with('u') { named } else { "" };
            for x in [
                "0", "1e-15", "1e-12", "1e-10", "1e-9", "1e-8", "1e-7", "1e-5",
            ] {
                for lower in ["-inf", "0"] {
                    let source = format!(
                        "variables z,x,y,w; x.lo={lower}; x.l={x}; y.l=2*x.l; w.l=0.7*x.l;
                         z.l=x.l; equations o,a,b,c; o.. z=e=x; {more}; a.. {a}; b.. {b}; c.. {c}"
                    );
                    assert_ne!(proven(&source), Some(true), "{a} {x} {lower}");
                }
            }
        }
    }

    #[test]
    fn a_point_beside_a_flat_one_is_not_proven() {
        for x in ["1+1e-6", "1+1e-8", "1-1e-7", "1"] {
            let source = format!(
                "variables z,x,y; x.l={x}; z.l=x.l; y.l=2; equations o,a,b,c;
                 o.. z=e=x; a.. sqr(x-1)=e=0; b.. y=e=2; c.. sqr(y)=e=4"
            );
            assert_ne!(proven(&source), Some(true), "{x}");
        }
    }

    #[test]
    fn no_solver_confirms_a_point_where_solutions_meet() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        // The start solves the equations within the tolerance.
        for solver in ["ipopt", "conopt"] {
            for x in ["1e-10", "1e-8", "1e-7", "1"] {
                let out = crate::run(&Job {
                    source: format!(
                        "set i/1*3/; alias(i,j); variables x(i),z; equations o,one(i,j);
                         x.l(i)={x}*(1-ord(i)/10); x.lo(i)=0; x.up(i)=10;
                         one(i,j)$(ord(i)<ord(j)).. x(i)*x(j)=e=0;
                         o.. z=e=sum(i,sqr(x(i)-ord(i))); model m/all/;
                         option nlp={solver}; solve m using nlp min z;"
                    ),
                    ..Default::default()
                });
                let s = &out["solves"][0];
                let cost = s["objective"].as_f64().unwrap_or(0.);
                assert!(s["model_status"] != 2 || cost < 13.5, "{solver} {x}: {out}");
            }
        }
    }

    /// The model status and the solution of an NLP with these statements.
    fn verdict(body: &str) -> Option<(i64, f64)> {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return None;
        }
        let out = crate::run(&Job {
            source: format!("{body} model m/all/; option nlp=ipopt; solve m using nlp min z;"),
            ..Default::default()
        });
        let s = &out["solves"][0];
        Some((
            s["model_status"].as_i64()?,
            s["objective"].as_f64().unwrap_or(0.),
        ))
    }

    #[test]
    fn a_name_for_the_product_does_not_hide_where_solutions_meet() {
        // The solver stops near the origin, where every x can leave zero.
        for (row, last) in [
            ("s(i,j)=e=x(i)*x(j)", "s(i,j)=e=0"),
            ("1000*s(i,j)=e=1000*x(i)*x(j)", "5*s(i,j)=e=0"),
            ("s(i,j)=e=2+x(i)*x(j)", "sqr(s(i,j))=e=4"),
        ] {
            for x in ["1e-9", "1e-5", "1e-3", "0.3", "1"] {
                for limit in ["", "option iterlim=20;"] {
                    let start = if row.contains('2') { "2" } else { "0" };
                    let found = verdict(&format!(
                        "set i/1*3/; alias(i,j); variables x(i),s(i,j),z; equations o,a(i,j),b(i,j);
                         x.l(i)={x}*(1-ord(i)/10); x.lo(i)=-10; x.up(i)=10; s.l(i,j)={start};
                         a(i,j)$(ord(i)<ord(j)).. {row}; b(i,j)$(ord(i)<ord(j)).. {last};
                         o.. z=e=sum(i,sqr(x(i)-ord(i))); {limit}"
                    ));
                    let wrong = found.is_some_and(|(status, z)| status == 2 && z > 13.5);
                    assert!(!wrong, "{row} {x} {limit}: {found:?}");
                }
            }
        }
    }

    #[test]
    fn the_unit_of_the_columns_does_not_hide_where_solutions_meet() {
        // Near zero, x*y/sqr(unit) changes by less than any tolerance.
        for unit in ["1", "1e2", "1e3", "1e5"] {
            for (row, start) in [
                ("s(i,j)=e=x(i)*x(j)/sqr(u)", 1e-2),
                ("s(i,j)=e=power(x(i)*x(j)/sqr(u),3)", 2e-3),
            ] {
                let found = verdict(&format!(
                    "scalar u/{unit}/; set i/1*3/; alias(i,j); variables x(i),s(i,j),z;
                     equations o,a(i,j),b(i,j); x.lo(i)=0; x.up(i)=10*u;
                     x.l(i)=u*{start}*(1+ord(i)/10); a(i,j)$(ord(i)<ord(j)).. {row};
                     b(i,j)$(ord(i)<ord(j)).. s(i,j)=e=0; o.. z=e=sum(i,sqr(x(i)/u-ord(i)));"
                ));
                let wrong = found.is_some_and(|(status, z)| status == 2 && z > 13.5);
                assert!(!wrong, "{row} {unit}: {found:?}");
            }
        }
    }

    #[test]
    fn an_optimum_with_a_free_or_weak_direction_is_kept() {
        for (body, best) in [
            // The equations are one curve. The bound of x ends the way.
            (
                "variables z,x,y; x.lo=0.5; x.up=9; y.lo=0.1; y.up=9; x.l=1; y.l=2;
                 equations o,a,b; o.. z=e=x; a.. x*y=e=2; b.. log(x)+log(y)=e=log(2);",
                0.5,
            ),
            // A small column in equations of a large one.
            (
                "variables z,x,y,w; x.l=0.03; y.l=2; w.l=30000; x.lo=1e-5; x.up=30;
                 y.lo=0.01; y.up=99; w.lo=30; w.up=1e7; equations o,a,b,c; o.. z=e=x;
                 a.. sqr((x+y+w)/30002.03+2)=e=9; b.. exp((w-y)/29998)=e=exp(1);
                 c.. x-2*y+w=e=29996.03;",
                0.03,
            ),
        ] {
            let found = verdict(body);
            let kept = found.is_none_or(|(status, z)| status == 2 && (z - best).abs() < 1e-5);
            assert!(kept, "{body}: {found:?}");
        }
    }

    #[test]
    fn a_correction_that_runs_off_leaves_the_point_unproven() {
        // y is measured in thousandths. x = y = 0 and w = 1.43 is better.
        let found = verdict(
            "set k/1*5/; variables z,x(k),y(k),w(k),s0(k),s1(k),s2(k);
             equations o,e0(k),e1(k),e2(k),e3(k),e4(k),e5(k);
             x.l(k)=1.97; y.l(k)=0.00192; w.l(k)=1.31;
             e0(k).. s1(k)=e=x(k)*w(k); e1(k).. s0(k)=e=0;
             e2(k).. s0(k)=e=x(k)*(y(k)/0.001); e3(k).. s2(k)=e=0;
             e4(k).. s2(k)=e=(y(k)/0.001)*w(k); e5(k).. s1(k)=e=0;
             o.. z=e=sum(k,sqr(x(k)-0.87)+sqr((y(k)/0.001)-0.84)+sqr(w(k)-1.43));",
        );
        let wrong = found.is_some_and(|(status, z)| status == 2 && z > 7.4);
        assert!(!wrong, "{found:?}");
    }

    #[test]
    fn many_copies_of_meeting_solutions_are_no_optimum() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        // Above the size limit of the dense tests. x = y = 0.5 is better.
        let out = crate::run(&Job {
            source: "set k/1*300/; variables x(k),y(k),z; equations e(k),f(k),o;
                     x.l(k)=2; y.l(k)=1; e(k).. sqr(x(k))-sqr(y(k))=e=0;
                     f(k).. x(k)*(x(k)-y(k))=e=0; o.. z=e=sum(k,sqr(x(k)-1)+y(k));
                     model m/all/; option nlp=ipopt; solve m using nlp min z;"
                .into(),
            ..Default::default()
        });
        let s = &out["solves"][0];
        let cost = s["objective"].as_f64().unwrap_or(0.);
        assert!(s["model_status"] != 2 || cost < 226., "{s}");
    }
}
