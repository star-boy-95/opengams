//! Local minimum checks for points without a convex dual bound.
//! Curvature tests and nearby starts can disprove a minimum, but do
//! not establish a global bound for a nonconvex objective.
mod curvature;
mod geometry;
pub(super) mod inertia;
mod isolated;
mod joint;
mod restore;
mod search;

use super::{
    Candidate, Diagnostic, Instant, Primal, Problem, Result, Solution, Solve, System, TOL,
};
pub(crate) use isolated::Held;
pub(super) use joint::null_space;
use std::f64::consts::SQRT_2;

pub(super) const DENSE: usize = 2000;
pub(super) const SMALL: usize = 500;
pub(super) const TIME: &str = "time limit";
pub(super) const STEPS: &str = "iteration limit";
const LONG: &str = "it took too long";
const MISSING: &str = "derivatives or a decomposition are missing";
const LARGE: &str = "the matrix of the equations could not be factored";
const MEET: &str = "the slopes of the equations vanish there";
const COLUMNS: &str = "more than 2,000 variables";
const FEW: usize = 50;
/// Updates of one entry in a factorization that every model may take.
const WORK: usize = 60_000_000;
/// Most directions along two coupled columns after another solver.
const COUPLED: usize = 2000;
/// Most columns of an equation that defines one of them.
const SHORT: usize = 5;
/// The least part of a column, or of a pair, in the flat directions.
const PART: f64 = 0.25;

// A negative result of a completed descent check is distinct from a
// missing derivative or an unsupported numerical operation.
pub(super) enum Minimum {
    Confirmed,
    Better(Candidate),
    Rejected(&'static str),
}

#[derive(Clone)]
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

pub(super) fn signs(n: usize) -> impl Iterator<Item = f64> {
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

    fn has_redundant_rows(&self, face: &Face) -> bool {
        let count = |flags: &[bool], value| flags.iter().filter(|&&v| v == value).count();
        count(&face.equal, true) > count(&face.fixed, false)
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
    /// Whether a factorization with so much work has to stop. Beyond `WORK`
    /// all factorizations of the check of a point together may take twice as
    /// long as the solve before it. Without a clock they stop there.
    fn late(&self, work: usize, seconds: f64) -> bool {
        let late =
            self.remaining() == 0. || work > WORK && seconds >= 2. * (self.before + self.checked);
        self.stopped.set(late);
        late
    }

    /// Factor a matrix for the check of a point.
    fn factor(
        &self,
        size: usize,
        entries: impl Iterator<Item = (usize, usize, f64)>,
    ) -> Option<inertia::Factors> {
        let (start, before) = (Instant::now(), self.factored.get());
        let spent = || before + start.elapsed().as_secs_f64();
        let found = inertia::factor(size, entries, |work| self.late(work, spent()));
        self.factored.set(spent());
        found
    }

    /// Without LAPACK the check is not there. Otherwise it has failed.
    fn dense(&self, why: &str) -> Diagnostic {
        if opengams_native::dense::available() {
            Diagnostic::gap(self.line, why)
        } else {
            Diagnostic::missing(self.line, why)
        }
    }
    pub(super) fn clip(&self, x: &mut [f64]) {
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

    /// Whether the slopes and the curvature at a point prove a minimum.
    pub(super) fn is_sharp(&mut self, c: &Candidate, at: &Primal) -> bool {
        let face = self.face(c, at);
        self.is_strict(c, at, &face)
    }

    pub(super) fn local_minimum(
        &mut self,
        p: &Problem,
        c: &Candidate,
        at: &Primal,
    ) -> Result<Minimum> {
        self.checked = self.started.elapsed().as_secs_f64();
        self.factored.set(0.);
        // Another check may have more time.
        self.held = self.held.take().filter(Held::proves);
        match self.descends(p, c, at) {
            // With enough equations the verdict rests on their slopes.
            Ok(Minimum::Confirmed) if self.may_meet(c, at) => {
                self.unchecked = Some(MEET);
                Ok(Minimum::Rejected(
                    "the slopes of the equations vanish, so other solutions can meet",
                ))
            }
            // The solve ends with its limit and the program goes on.
            Err(_) if self.remaining() == 0. => {
                self.unchecked = Some(TIME);
                Ok(Minimum::Rejected(
                    "time limit reached while checking for descent",
                ))
            }
            Err(e) if !e.missing => {
                self.unchecked = Some(MISSING);
                Ok(Minimum::Rejected("the check for descent failed"))
            }
            found => found,
        }
    }

    fn descends(&mut self, p: &Problem, c: &Candidate, at: &Primal) -> Result<Minimum> {
        self.time_left()?;
        if self.iterations >= self.limit.iterations {
            self.unchecked = Some(STEPS);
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
        let inertia = c.iterations > 0 && c.regularization == 0.;
        let large = x.len().max(at.values.len()) > DENSE;
        // Above this size no dense search follows, unless the solver had to
        // change the curvature.
        let brief = self.brief && x.len() > FEW && !(large && inertia);
        // Where the equations leave no direction, there is no curvature to
        // check. Otherwise the sparse proof covers every direction at once.
        // Small models keep the dense check, which also searches them.
        let strict =
            x.len() > FEW && (self.is_determined(c, at, &face) || self.is_strict(c, at, &face));
        let mut modes = if strict {
            geometry::Modes::default()
        } else if brief {
            self.postponed = true;
            return Ok(Minimum::Rejected("the dense search for descent is due"));
        } else {
            self.modes(p, c, at, &face)?
        };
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
        // Restarts cannot confirm such a point: see below. But a direction can
        // also seem flat for its unit alone, as a profit of zero beside a
        // revenue of millions.
        if !modes.flat.is_empty()
            && self.has_redundant_rows(&face)
            && !super::blurred(p, &c.primal)
            && self.is_isolated(c, &face)
        {
            return Ok(Minimum::Confirmed);
        }
        let probe = self.probe(p, c, at, &face, &modes)?;
        self.time_left()?;
        let weak = !modes.flat.is_empty();
        let (negative, sampled) = (modes.negative, modes.sampled);
        let endpoint = modes.endpoint.take();
        let mut joint = Ok(None);
        if probe.descent.is_none() && !negative && !sampled {
            let modes = (!strict).then_some(&modes);
            joint = self.briefly(|s| s.jointly(p, c, at, &face, modes));
            self.time_left()?;
        }
        self.weak = weak;
        // Without a flat direction the point is a minimum, and where only
        // the objective bends, always in the same way, as well.
        self.unchecked = match &joint {
            _ if !weak => None,
            _ if sampled && x.len() > DENSE => Some(COLUMNS),
            _ if sampled => Some("more than 2,000 equations"),
            Err(why) if !self.is_quadratic(p, c, at, &face) => Some(why),
            _ => None,
        };
        let joint = joint.unwrap_or(None);
        let descent = probe.descent.is_some() || joint.is_some();
        self.descent = negative || descent;
        // IPOPT refuses more equations than free columns. So no restart
        // could show that a flat direction leads back to this point.
        if weak && !self.descent && self.has_redundant_rows(&face) {
            return Ok(Minimum::Rejected(
                "redundant equations preclude restarts near a flat nonlinear point",
            ));
        }
        if x.len() > SMALL && inertia && !self.descent && (large || !weak) {
            return Ok(Minimum::Confirmed);
        }
        let incomplete = probe.incomplete;
        let mut starts = self.nearby(x);
        if let (Some(last), Some(endpoint)) = (starts.last_mut(), endpoint) {
            *last = endpoint;
        }
        let mut returned = starts.len() == 2 && !descent;
        let other_units = probe.other_units;
        let ways = probe.ways();
        let last = if other_units {
            ways.collect()
        } else {
            starts.splice(0..0, ways);
            Vec::new()
        };
        // It lies exactly in the middle of the other columns. The point
        // that a search beside it finds is easier to confirm.
        starts.extend(joint);
        // What the usual search finds goes first.
        starts.extend(last);
        let mut solved = false;
        let mut unresolved = false;
        let mut lower = false;
        // Without IPOPT there are no restarts. As after restarts that fail, only
        // curvature in every direction can then confirm the point.
        if !opengams_native::nonlinear::available() {
            starts.clear();
            returned = false;
        }
        let mut starts = std::collections::VecDeque::from(starts);
        let mut onward = ONWARD;
        while let Some(start) = starts.pop_front() {
            if self.remaining() == 0. || self.iterations >= self.limit.iterations {
                returned = false;
                break;
            }
            let trial = self.candidate(p, &start, true)?;
            solved |= trial.status == 0;
            returned &= trial.status == 0;
            let moved = self.moved(x, &trial.primal);
            if incomplete && moved {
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
                    self.improved = true;
                    return Ok(Minimum::Better(trial));
                }
                lower = true;
                // On a flat way down a search stops early, where the
                // equations hold less exactly. Go on from there.
                if trial.status == 0 && onward > 0 {
                    onward -= 1;
                    starts.push_back(trial.primal);
                }
            } else if drop + 64. * ulp(target) > TOL && moved {
                unresolved = true;
            }
        }
        if descent || negative {
            return Ok(Minimum::Rejected(
                "nonlinear stationary point has a feasible descent or negative curvature",
            ));
        }
        // A price can be too small to hold its column in this check, and large
        // enough to leave no way down. A solver then ends a little off the
        // bound, at no better point. The sparse proof counts such prices.
        let open = self.settled && incomplete && !self.elsewhere && !returned && !lower;
        if open && solved && !unresolved && !(large && !inertia) && self.is_strict(c, at, &face) {
            return Ok(Minimum::Confirmed);
        }
        if unresolved
            || !solved && (weak || !inertia)
            || (incomplete || self.elsewhere || large && !inertia) && !returned
        {
            return Ok(Minimum::Rejected(
                "inconclusive restarts near nonlinear point",
            ));
        }
        Ok(Minimum::Confirmed)
    }
}

/// The end of another solver as IPOPT would have reported it.
pub(super) fn reported(p: &Problem, s: &Solve, other: &Solution) -> Candidate {
    let sign = if s.maximize { -1. } else { 1. };
    let rows = p.rows.iter().zip(&other.duals);
    Candidate {
        status: 0,
        primal: other.primal.clone(),
        lower_dual: other.reduced.iter().map(|r| (sign * r).max(0.)).collect(),
        upper_dual: other.reduced.iter().map(|r| (-sign * r).max(0.)).collect(),
        multipliers: rows
            .filter(|(r, _)| r.sense != "n")
            .map(|(_, price)| -sign * price)
            .collect(),
        iterations: 0,
        regularization: 0.,
    }
}

/// A better point or none, or why the search is not finished.
type Found = std::result::Result<Option<Vec<f64>>, &'static str>;

/// Better points on one way down, the nearest first, or why the search is
/// not finished.
type Ways = std::result::Result<Vec<Vec<f64>>, &'static str>;

/// Searches that go on from a better point that is not exact enough.
const ONWARD: usize = 3;

/// Passes over the equations that correct their prices.
const PRICES: usize = 5;

/// Better points than the claimed minimum of another solver, along a
/// direction in which the curvature is negative or zero. An error says
/// why the search is not finished, so that a saddle may be left.
/// The solve has already taken the time `spent`.
pub(super) fn descent(p: &Problem, s: &Solve, claim: &Solution, spent: f64, seconds: f64) -> Ways {
    let n = p.cols.len();
    if (claim.primal.len(), claim.reduced.len()) != (n, n) || claim.duals.len() != p.rows.len() {
        return Ok(Vec::new());
    }
    let failed = |_| MISSING;
    let mut system = System::new(p, s).map_err(failed)?;
    system.limit.seconds = seconds;
    system.before = spent;
    let found = system.beside(p, reported(p, s, claim));
    if system.remaining() <= 0. && !matches!(&found, Ok(Ok(ways)) if !ways.is_empty()) {
        return Err(TIME);
    }
    let mut ways = found.map_err(failed)??;
    ways.retain(|y| crate::auglag::beats(p, s, y, &claim.primal));
    Ok(ways)
}

impl System {
    fn beside(&mut self, p: &Problem, c: Candidate) -> Result<Ways> {
        let n = p.cols.len();
        let at = self.primal(p, &c.primal)?;
        let c = &self.priced(c, &at);
        let face = self.face(c, &at);
        if n > FEW && self.is_strict(c, &at, &face) {
            let better = self.briefly(|s| s.jointly(p, c, &at, &face, None));
            return Ok(Ok(better.unwrap_or(None).into_iter().collect()));
        }
        if n > DENSE {
            return Ok(Err(COLUMNS));
        }
        let mut modes = self.modes(p, c, &at, &face)?;
        modes.lenient = true;
        let probe = self.probe(p, c, &at, &face, &modes)?;
        let ways = probe.ways().chain(modes.endpoint.take());
        let ways = ways.collect::<Vec<_>>();
        if !ways.is_empty() {
            return Ok(Ok(ways));
        }
        if modes.sampled {
            return Ok(Err("too many equations"));
        }
        if self.is_quadratic(p, c, &at, &face) {
            return Ok(Ok(Vec::new()));
        }
        // Pairs first, and then more columns together.
        let mut all = true;
        if !modes.flat.is_empty() {
            let pairs;
            (pairs, all) = self.coupled(&face, &modes);
            let positive = modes.positive.iter().filter(|m| m.value > joint::WEAK);
            let modes = geometry::Modes {
                positive: positive.cloned().collect(),
                flat: pairs,
                sampled: true,
                lenient: true,
                ..Default::default()
            };
            let probe = self.probe(p, c, &at, &face, &modes)?;
            if probe.descent.is_some() {
                return Ok(Ok(probe.ways().collect()));
            }
        }
        let (better, tried) = self.jointly(p, c, &at, &face, Some(&modes))?;
        Ok(match better {
            None if !(all && tried) => Err("too many products of variables"),
            better => Ok(better.into_iter().collect()),
        })
    }

    /// The built-in solver gives an equation the price 0 if it holds from the
    /// start. But a column that only the equation ties down fixes its price,
    /// and without it the equation's curvature is missing.
    pub(super) fn priced(&self, mut c: Candidate, at: &Primal) -> Candidate {
        let face = self.face(&c, at);
        let Some((objective, sign)) = self.problem.objective else {
            return c;
        };
        let inside = |j: usize| {
            let (lo, up) = (self.problem.lower[j], self.problem.upper[j]);
            let edge = 1e-7 * face.scale[j];
            !face.pinned[j] && c.primal[j] - lo > edge && up - c.primal[j] > edge
        };
        let inside: Vec<_> = (0..c.primal.len()).map(inside).collect();
        // It reports the slope of such a column as a reduced cost.
        for (j, _) in inside.iter().enumerate().filter(|(_, inside)| **inside) {
            (c.lower_dual[j], c.upper_dual[j]) = (0., 0.);
        }
        let mut rows = vec![Vec::new(); at.values.len()];
        let duals = c.upper_dual.iter().zip(&c.lower_dual);
        let mut slopes: Vec<_> = duals.map(|(up, lo)| up - lo).collect();
        slopes[objective] += sign;
        for (&[i, j], &g) in self.problem.jacobian.iter().zip(&at.jac) {
            rows[i as usize].push((j as usize, g));
            slopes[j as usize] += g * c.multipliers[i as usize];
        }
        let missing = |(i, _): &(usize, _)| face.equal[*i] && c.multipliers[*i] == 0.;
        let missing: Vec<_> = rows.iter().enumerate().filter(missing).collect();
        for _ in 0..PRICES {
            let mut changed = false;
            for &(i, row) in &missing {
                let weight = |&(j, g): &(usize, f64)| (g * face.scale[j]).abs();
                let free = row.iter().filter(|(j, _)| inside[*j]);
                let Some(&(j, g)) = free.max_by(|a, b| weight(a).total_cmp(&weight(b))) else {
                    continue;
                };
                let price = -slopes[j] / g;
                let moved = |&(k, g): &(usize, f64)| slopes[k] + g * price;
                let before = row.iter().map(|&(k, _)| slopes[k].abs() * face.scale[k]);
                let after = row.iter().map(|e| moved(e).abs() * face.scale[e.0]);
                if !price.is_normal() || after.sum::<f64>() > 0.5 * before.sum::<f64>() {
                    continue;
                }
                for &(k, g) in row {
                    slopes[k] += g * price;
                }
                c.multipliers[i] += price;
                changed = true;
            }
            if !changed {
                break;
            }
        }
        c
    }

    /// Whether only the objective is nonlinear, and its curvature is the same
    /// everywhere. Then no direction leads down that has none.
    fn is_quadratic(&mut self, p: &Problem, c: &Candidate, at: &Primal, face: &Face) -> bool {
        let own = self.explicit_objective(at).map(|(i, ..)| i);
        let mut rows = p.rows.iter().filter(|r| r.sense != "n").enumerate();
        if rows.any(|(i, r)| r.affine.is_none() && own != Some(i)) {
            return false;
        }
        let Ok(here) = self.hessian(&c.primal, &c.multipliers, &face.pinned) else {
            return false;
        };
        let most = here.iter().fold(0_f64, |a, v| a.max(v.abs()));
        [0.01, 0.1, 1.].into_iter().all(|away| {
            let mut y = c.primal.clone();
            for (j, y) in y.iter_mut().enumerate() {
                *y += away * face.scale[j] * ((j + 1) as f64 * SQRT_2).sin();
            }
            self.clip(&mut y);
            let there = self.hessian(&y, &c.multipliers, &face.pinned);
            there.is_ok_and(|there| {
                let mut pairs = here.iter().zip(&there);
                pairs.all(|(a, b)| (a - b).abs() <= 1e-12 * most)
            })
        })
    }

    /// Every pair of columns that share a term, where the point is flat,
    /// and whether these are all. The modes may mix such a pair with all the
    /// others. For `u*v` with `u =e= sqr(x)`, x belongs to the pair as well.
    fn coupled(&self, face: &Face, modes: &geometry::Modes) -> (Vec<Vec<f64>>, bool) {
        // The modes are orthogonal in units of the scale of each column.
        let share = |v: &[f64], j: usize| v[j] / face.scale[j].powi(2);
        let part = |modes: &[&Vec<f64>]| {
            let part = |j| modes.iter().map(|v| share(v, j) * v[j]).sum::<f64>();
            (0..face.scale.len()).map(part).collect::<Vec<_>>()
        };
        // A flat direction of all columns together, such as their common
        // size, has only a small part in each pair.
        let flat = modes.flat.iter().collect::<Vec<_>>();
        let flatness = part(&flat);
        let weak = modes.positive.iter().filter(|m| m.value <= joint::WEAK);
        let flat = flat.into_iter().chain(weak.map(|m| &m.vector));
        let flat = flat.collect::<Vec<_>>();
        let movable = part(&flat).iter().map(|&v| v > PART).collect::<Vec<_>>();
        let near = self.definitions(&movable);
        let mut tried = std::collections::BTreeSet::new();
        let mut pairs = Vec::new();
        for &[a, b] in &self.problem.hessian {
            let (a, b) = (a as usize, b as usize);
            if a == b {
                continue;
            }
            if self.remaining() <= 0. {
                return (pairs, false);
            }
            for (&i, &j) in near[a]
                .iter()
                .flat_map(|i| near[b].iter().map(move |j| (i, j)))
            {
                if i == j
                    || flatness[i] + flatness[j] <= PART
                    || !tried.insert((i.min(j), i.max(j)))
                {
                    continue;
                }
                for side in [1., -1.] {
                    let mut d = vec![0.; face.scale.len()];
                    for v in &flat {
                        geometry::add_to(&mut d, v, share(v, i) + side * share(v, j));
                    }
                    if geometry::dot(&d, &d) > 0.5 {
                        if pairs.len() >= COUPLED {
                            return (pairs, false);
                        }
                        pairs.push(d);
                    }
                }
            }
        }
        (pairs, true)
    }

    /// The movable columns that each column stands for: itself, and those
    /// next to it in a short equation.
    fn definitions(&self, movable: &[bool]) -> Vec<Vec<usize>> {
        let mut rows = vec![Vec::new(); self.problem.row_lower.len()];
        for &[i, j] in &self.problem.jacobian {
            rows[i as usize].push(j as usize);
        }
        let mut near = (0..movable.len()).map(|j| vec![j]).collect::<Vec<_>>();
        let bounds = self.problem.row_lower.iter().zip(&self.problem.row_upper);
        let short = rows.iter().zip(bounds);
        for (row, _) in short.filter(|(row, (lo, up))| lo == up && row.len() <= SHORT) {
            for &a in row {
                near[a].extend(row);
            }
        }
        for near in &mut near {
            near.retain(|&j| movable[j]);
            near.sort_unstable();
            near.dedup();
        }
        near
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn nonconvex_minimum_counts_the_two_restarts() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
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
    fn a_direction_that_is_flat_for_its_unit_alone_is_none() {
        if !opengams_native::precise::available()
            || opengams_native::dense::symmetric(vec![1.], 1).is_err()
        {
            return;
        }
        // The profit g moves its price by 1/k only, and one equation too
        // many agrees with the others. In the last model z can fall with x.
        for (k, last, confirmed) in [
            ("1e2", "x=e=0", true),
            ("1e10", "x=e=0", true),
            ("1e10", "x*g=e=0", false),
        ] {
            let (p, s) = crate::nonlinear::tests::generated(&format!(
                "scalar k/{k}/; variables z,g,p,l,y,x; equations a,b,c,d,e,f,o; p.l=1; l.l=1; y.l=k; z.l=1;
                 a.. p*y=e=k; b.. y=e=k; c.. l=e=1+g/k; d.. g=e=(p-l)*y; e.. p*y=e=l*y+g; f.. {last};
                 x.l=0; o.. z=e=p+x; x.lo=-1;"
            ));
            let mut system = System::new(&p, &s).unwrap();
            let x: Vec<_> = p.cols.iter().map(|v| v.initial).collect();
            let at = system.inspect(&p, &x).unwrap().unwrap().at;
            let c = Candidate {
                status: 0,
                lower_dual: vec![0.; x.len()],
                upper_dual: vec![0.; x.len()],
                multipliers: vec![0.; at.values.len()],
                primal: x,
                iterations: 1,
                regularization: 0.,
            };
            let found = system.local_minimum(&p, &c, &at).unwrap();
            assert_eq!(matches!(found, Minimum::Confirmed), confirmed, "{k} {last}");
        }
    }

    #[test]
    fn an_infinite_curvature_at_a_bound_leaves_the_minimum() {
        if !opengams_native::nonlinear::available()
            || !opengams_native::precise::available()
            || opengams_native::dense::symmetric(vec![1.], 1).is_err()
        {
            return;
        }
        // m**1.8 has no second derivative at 0: m is fixed there, or ends
        // beside it. With the other sign it has to leave.
        for (bounds, term, at) in [
            ("m.fx=0;", "-m**1.8", 0.),
            ("m.up=1.2; m.l=0.4;", "-m**1.8", 0.),
            ("m.up=1.2; m.l=0;", "+m**1.8", 1.2),
        ] {
            let out = crate::run(&crate::Job {
                source: format!(
                    "positive variables k,m,c; variable u; equations o,a; k.lo=1; k.up=50;
                     c.lo=0.01; c.l=1; {bounds} o.. u=e=log(c)-0.1*k; a.. c=e=2*k**0.25{term};
                     model mm/all/; mm.holdfixed=0; option nlp=ipopt; solve mm using nlp max u;"
                ),
                options: Default::default(),
            });
            let solve = &out["solves"][0];
            assert_eq!(solve["model_status"], 2, "{term}: {out}");
            let names = solve["columns"].as_array().unwrap();
            let m = names.iter().position(|c| c[0] == "m").unwrap();
            assert!(
                (solve["primal"][m].as_f64().unwrap() - at).abs() < 1e-3,
                "{out}"
            );
        }
    }
    fn status(source: String) -> (u64, f64) {
        let options = Default::default();
        let out = crate::run(&crate::Job { source, options });
        let solve = &out["solves"][0];
        let status = solve["model_status"].as_u64();
        let value = solve["objective"].as_f64().unwrap_or(0.);
        (status.unwrap_or_else(|| panic!("{out}")), value)
    }
    #[test]
    fn repeated_equations_do_not_hide_a_free_direction() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        // Three rows say x = y/1e4 and leave the point free along that line,
        // where the objective falls for each of these slopes. The least
        // values are 5.2482, 3.0453 and 0.0058.
        for slope in ["+1.79", "-1", "-3"] {
            let (status, value) = status(format!(
                "variables z,x,y,v,w,p,q; equations o,a,b,c,d,e,f,g,h; positive variable p;
                 q.lo=-1e-4; x.l=1.508; y.l=7780; v.l=0.01576; w.l=-1.348; p.l=8e-7; q.l=1.1e-6;
                 o.. z=e=0.83*sqr(v/0.01-1.12)+0.89*sqr(w-1.96)+1.64*sqr(x-0.91){slope}*y/1e4
                     +1.76*sqr(p/1e-4-1.32)+2.83*sqr(q/1e-4-1.63);
                 a.. sqr(x-y/1e4)=e=0; b.. x*(x-y/1e4)=e=0; c.. sqr(x)-sqr(y/1e4)=e=0;
                 d.. v*w/0.01=e=0; e.. sqr(p/1e-4)*q/1e-4=e=0; h.. 2*v*w/0.01=e=0;
                 f.. p*q/1e-8*(p+q)/1e-4=e=0; g.. p/1e-4*sqr(q/1e-4)=e=0;
                 model m/all/; solve m using nlp min z;"
            ));
            assert_eq!(status, 7, "{slope}: {value}");
        }
        // Repeated equations at a real minimum change nothing.
        for (rows, least) in [
            ("a.. sqr(x)-sqr(y)=e=0; b.. x*(x-y)=e=0;", 0.5),
            ("a.. x*y=e=0; b.. x*y*exp(y)+2*x*y=e=0;", 1.),
        ] {
            let (status, value) = status(format!(
                "variables x,y,z; equations o,a,b; x.l=1.1; y.l=0.9;
                 o.. z=e=sqr(x-1)+sqr(y-2); {rows} model m/all/; solve m using nlp min z;"
            ));
            assert_eq!(status, 2, "{rows}");
            assert!((value - least).abs() < 1e-5, "{rows}: {value}");
        }
    }
    #[test]
    fn a_saddle_that_only_three_columns_leave_is_no_minimum() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        // With the factor 5 the first three columns together reach -2. With
        // 1 the origin is the minimum.
        for solver in ["ipopt", "auglag"] {
            for n in [8, 17, 40, 60] {
                for (factor, least) in [(5, -2.), (1, 0.)] {
                    for start in ["0", "0.01*sin(7*ord(i))", "0.8*sin(3*ord(i))"] {
                        let (status, value) = status(format!(
                            "set i/1*{n}/; variables x(i),z; equation o; x.lo(i)=-1; x.up(i)=1;
                             o.. z=e=sum(i,power(x(i),4))-{factor}*sqr(x('1'))*x('2')*x('3');
                             x.l(i)={start}; model m/all/; option nlp={solver}; solve m using nlp min z;"
                        ));
                        let case = format!("{solver} {n} {factor} {start}: {status} {value}");
                        assert!(status == 7 || (value - least).abs() < 1e-4, "{case}");
                        assert!(n > 17 || solver == "auglag" || status == 2, "{case}");
                    }
                }
            }
        }
    }
    #[test]
    fn a_saddle_is_found_whatever_the_units_of_its_columns() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        // Columns 1 to 3 leave the origin together if the factor is 5. The
        // others share terms with them and keep every column there alone.
        for solver in ["ipopt", "auglag"] {
            for units in ["1,1,10,0.1,0.1", "10,1,1,0.1,10", "0.1,10,1,1,10"] {
                for rows in ["", "l(i).. x(i)=e=2*y(i);"] {
                    for (factor, saddle) in [(5, true), (1, false)] {
                        let sizes: String = units
                            .split(',')
                            .enumerate()
                            .map(|(i, u)| format!("s('{}')={u}; ", i + 1))
                            .collect();
                        let list = if rows.is_empty() { "" } else { ",l(i)" };
                        let (status, value) = status(format!(
                            "set i/1*5/; parameter s(i); {sizes}
                             variables x(i),y(i),z; equations o{list}; x.lo(i)=-9; x.up(i)=9;
                             o.. z=e=sum(i,power(x(i)/s(i),4))+sqr(x('4')/s('4')*x('2')/s('2'))
                                 +sqr(x('4')/s('4')*x('1')/s('1'))+sqr(x('5')/s('5')*x('3')/s('3'))
                                 -{factor}*sqr(x('1')/s('1'))*x('2')/s('2')*x('3')/s('3');
                             {rows} model m/all/; option nlp={solver}; solve m using nlp min z;"
                        ));
                        let case = format!("{solver} {units} {rows} {factor}: {status} {value}");
                        assert!(status == 7 || saddle == (value < -1e-3), "{case}");
                        assert!(saddle || status == 2, "{case}");
                    }
                }
            }
        }
    }
    #[test]
    fn equations_that_hold_every_flat_column_do_not_hide_a_saddle() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        // IPOPT ends a little beside the saddle, where every column bends up.
        for (factor, saddle) in [(5, true), (1, false)] {
            let (status, value) = status(format!(
                "set i/1*60/; variables x(i),y(i),z; equations o,l(i); x.lo(i)=-9; x.up(i)=9;
                 x.l(i)=0.02*sin(7*ord(i)); y.l(i)=x.l(i)/2; l(i).. x(i)=e=2*y(i);
                 o.. z=e=sum(i,power(x(i),4))-{factor}*sqr(x('7'))*x('20')*x('41');
                 model m/all/; option nlp=ipopt; solve m using nlp min z;"
            ));
            let case = format!("{factor}: {status} {value}");
            assert!(status == 2 && saddle == (value < -1e-3), "{case}");
        }
    }
    #[test]
    fn a_search_that_no_verdict_needs_leaves_time_for_the_others() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        let (status, value) = status(
            "set i/1*300/; variables x(i),y(i),z; equations o,l(i); x.lo(i)=-9; x.up(i)=9;
             x.l(i)=0.02*sin(7*ord(i)); y.l(i)=x.l(i)/2; l(i).. x(i)=e=2*y(i);
             o.. z=e=sum(i,power(x(i),4)+sqr(x(i)*x(i++1))); model m/all/;
             option nlp=ipopt, reslim=3; solve m using nlp min z;"
                .into(),
        );
        assert!(status == 2 && value.abs() < 1e-9, "{status} {value}");
    }
    #[test]
    fn only_a_curvature_that_changes_asks_for_pairs() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        let head =
            "set i/1*5/; variables x(i),z; equations o,s; x.l(i)=0.2; x.lo(i)=-9; x.up(i)=9;";
        for (objective, row, expected) in [
            ("sqr(x('1')+x('2'))", "sum(i,x(i))=e=1", true),
            (
                "sqr(x('1')+x('2'))+1e-3*power(x('3'),3)",
                "sum(i,x(i))=e=1",
                false,
            ),
            ("sqr(x('1')+x('2'))", "sum(i,sqr(x(i)))=l=1", false),
        ] {
            let job = crate::Job {
                source: format!(
                    "{head} o.. z=e={objective}; s.. {row}; model m/all/; solve m using nlp min z;"
                ),
                options: crate::Options {
                    check_only: true,
                    ..Default::default()
                },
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
            let n = p.cols.len();
            let c = Candidate {
                status: 0,
                primal: vec![0.2; n],
                lower_dual: vec![0.; n],
                upper_dual: vec![0.; n],
                multipliers: vec![-1., 0.],
                iterations: 1,
                regularization: 0.,
            };
            let at = system.inspect(&p, &c.primal).unwrap().unwrap().at;
            let face = system.face(&c, &at);
            let found = system.is_quadratic(&p, &c, &at, &face);
            assert_eq!(found, expected, "{objective} {row}");
        }
    }
    #[test]
    fn a_search_without_time_is_named_only_beside_a_flat_direction() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        for (term, searched, expected) in [
            ("power(x(i),4)", 0., None),
            ("power(x(i),4)", 1e3, Some(LONG)),
            // No direction is flat here, and none bends down here.
            ("sqr(x(i))+power(x(i),4)", 1e3, None),
            ("sqr(x(i)-x(i++1))", 1e3, None),
        ] {
            let source = format!(
                "set i/1*20/; variables x(i),z; equation o; o.. z=e=sum(i,{term}); model m/all/;"
            );
            let job = crate::Job {
                source,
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
            // The time that such searches may take is used up.
            system.searched = searched;
            let n = p.cols.len();
            let c = Candidate {
                status: 0,
                primal: vec![0.; n],
                lower_dual: vec![0.; n],
                upper_dual: vec![0.; n],
                multipliers: vec![-1.],
                iterations: 1,
                regularization: 0.,
            };
            let at = system.inspect(&p, &c.primal).unwrap().unwrap().at;
            let found = system.local_minimum(&p, &c, &at).unwrap();
            assert!(matches!(found, Minimum::Confirmed), "{term}");
            assert_eq!(system.unchecked, expected, "{term} {searched}");
        }
    }
    #[test]
    fn a_point_where_solutions_can_meet_has_a_reason() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        for (row, expected) in [("x*y", Some(MEET)), ("x+y", None)] {
            let job = crate::Job {
                source: format!(
                    "variables x,y,s,z; equations o,a,b,c; o.. z=e=sqr(x)+sqr(y);
                     a.. s=e=0; b.. s=e={row}; c.. x=e=y; model m/all/;"
                ),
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
            let n = p.cols.len();
            let c = Candidate {
                status: 0,
                primal: vec![0.; n],
                lower_dual: vec![0.; n],
                upper_dual: vec![0.; n],
                multipliers: vec![-1., 0., 0., 0.],
                iterations: 1,
                regularization: 0.,
            };
            let at = system.inspect(&p, &c.primal).unwrap().unwrap().at;
            let found = system.local_minimum(&p, &c, &at).unwrap();
            assert_eq!(matches!(found, Minimum::Confirmed), expected.is_none());
            assert_eq!(system.unchecked, expected, "{row}");
        }
    }
    #[test]
    fn long_factorizations_may_take_twice_as_long_as_the_solve() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        let job = crate::Job {
            source: "variables x,z; equation o; o.. z=e=sqr(x); model m/all/;".into(),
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
        // Before, all factorizations of this check, and work.
        for (solve, factored, work, stops) in [
            (0., 9., WORK, false),
            (0., 0., WORK + 1, true),
            (100., 199., WORK + 1, false),
            (100., 200., WORK + 1, true),
        ] {
            system.before = solve;
            assert_eq!(
                system.late(work, factored),
                stops,
                "{solve} {factored} {work}"
            );
        }
        system.limit.seconds = 0.;
        assert!(system.late(0, 0.));
    }
    #[test]
    fn a_flat_minimum_with_too_many_rows_for_the_check_is_named() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        for (rows, open) in [(1, false), (2010, true)] {
            let out = crate::run(&crate::Job {
                source: format!(
                    "set i/1*4/, k/1*{rows}/; variables x(i),z; equations f,g(k);
                     x.lo(i)=-1; x.up(i)=1; x.l(i)=0.3; g(k).. x('1')+x('2')=l=2+ord(k);
                     f.. z=e=sqr(x('1')-x('2'))+sqr(x('1')-x('3'))*sqr(x('4'));
                     model m/all/; option nlp=ipopt; solve m using nlp min z;"
                ),
                options: crate::Options {
                    output: crate::Output::Summary,
                    ..Default::default()
                },
            });
            let solve = &out["solves"][0];
            assert_eq!(solve["model_status_code"], 2, "{out}");
            let message = solve["message"].as_str().unwrap();
            assert_eq!(message.contains("more than 2,000 equations"), open, "{out}");
        }
    }
    #[test]
    fn a_pair_beside_a_flat_saddle_is_found_although_each_column_bends_up() {
        if !opengams_native::precise::available() {
            return;
        }
        let (status, value) = status(
            "set i/1*17/; variables x(i),z; equation o; x.lo(i)=-1; x.up(i)=1;
             x.l(i)=0.6*sin(ord(i)); option nlp=auglag;
             o.. z=e=-sum(i,power(x(i),4))+1.5*sqr(x('3')*x('4'))+x('3')*power(x('4'),3)
                 -2*sqr(x('16')*x('12'))-0.5*sqr(x('13')*x('17'));
             model m/all/; solve m using nlp max z;"
                .into(),
        );
        assert!(status == 7 || value > 0.4, "{status} {value}");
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
