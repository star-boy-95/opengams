//! Local minimum checks for points without a convex dual bound.
//! Curvature tests and nearby starts can disprove a minimum, but do
//! not establish a global bound for a nonconvex objective.
mod curvature;
mod geometry;
mod inertia;
mod isolated;
mod restore;
mod search;

use super::{Candidate, Diagnostic, Primal, Problem, Result, Solution, Solve, System, TOL};
use std::f64::consts::SQRT_2;

pub(super) const DENSE: usize = 2000;
pub(super) const SMALL: usize = 500;
const FEW: usize = 50;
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

    pub(super) fn local_minimum(
        &mut self,
        p: &Problem,
        c: &Candidate,
        at: &Primal,
    ) -> Result<Minimum> {
        match self.descends(p, c, at) {
            // With enough equations the verdict rests on their slopes.
            Ok(Minimum::Confirmed) if self.may_meet(c, at) => Ok(Minimum::Rejected(
                "the slopes of the equations vanish, so other solutions can meet",
            )),
            // The solve ends with its limit and the program goes on.
            Err(_) if self.remaining() == 0. => Ok(Minimum::Rejected(
                "time limit reached while checking for descent",
            )),
            Err(e) if !e.missing => Ok(Minimum::Rejected("the check for descent failed")),
            found => found,
        }
    }

    fn descends(&mut self, p: &Problem, c: &Candidate, at: &Primal) -> Result<Minimum> {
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
        // Where the equations leave no direction, there is no curvature to
        // check. Otherwise the sparse proof covers every direction at once.
        // Small models keep the dense check, which also searches them.
        let strict =
            x.len() > FEW && (self.is_determined(c, at, &face) || self.is_strict(c, at, &face));
        let modes = if strict {
            geometry::Modes::default()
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
        // IPOPT refuses more equations than free columns. So no restart
        // could show that a flat direction leads back to this point. But a
        // direction can also seem flat for its unit alone, as a profit of
        // zero beside a revenue of millions.
        if !modes.flat.is_empty() && self.has_redundant_rows(&face) {
            return Ok(if self.is_isolated(c, &face) {
                Minimum::Confirmed
            } else {
                Minimum::Rejected(
                    "redundant equations preclude restarts near a flat nonlinear point",
                )
            });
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
                    self.improved = true;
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
            || (probe.incomplete || self.elsewhere || large && !inertia) && !returned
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

/// A better point than the claimed minimum of another solver, along a
/// direction in which the curvature is negative or zero. An error says
/// why the search is not finished, so that a saddle may be left.
pub(super) fn descent(p: &Problem, s: &Solve, claim: &Solution, seconds: f64) -> Found {
    let n = p.cols.len();
    if (claim.primal.len(), claim.reduced.len()) != (n, n) || claim.duals.len() != p.rows.len() {
        return Ok(None);
    }
    let failed = |_| "derivatives or a decomposition are missing";
    let mut system = System::new(p, s).map_err(failed)?;
    system.limit.seconds = seconds;
    let found = system.beside(p, &reported(p, s, claim));
    if system.remaining() <= 0. && !matches!(found, Ok(Ok(Some(_)))) {
        return Err("time limit");
    }
    found.map_err(failed)?
}

impl System {
    fn beside(&mut self, p: &Problem, c: &Candidate) -> Result<Found> {
        let n = p.cols.len();
        let at = self.primal(p, &c.primal)?;
        let face = self.face(c, &at);
        if n > FEW && self.is_strict(c, &at, &face) {
            return Ok(Ok(None));
        }
        if n > DENSE {
            return Ok(Err("more than 2,000 variables"));
        }
        let mut modes = self.modes(p, c, &at, &face)?;
        modes.lenient = true;
        let probe = self.probe(p, c, &at, &face, &modes)?;
        if probe.descent.is_some() || modes.endpoint.is_some() {
            return Ok(Ok(probe.descent.or(modes.endpoint)));
        }
        if modes.sampled {
            return Ok(Err("too many equations"));
        }
        if modes.flat.is_empty() {
            return Ok(Ok(None));
        }
        // A search ends a little beside a saddle, where a column on its own
        // already bends up weakly. To follow that curve would lead away.
        let bends = |m: &geometry::Mode| m.value > TOL.sqrt();
        let (positive, weak) = modes.positive.into_iter().partition(bends);
        let (flat, all) = self.coupled(&face, modes.flat, weak);
        let modes = geometry::Modes {
            positive,
            flat,
            sampled: true,
            lenient: true,
            ..Default::default()
        };
        let probe = self.probe(p, c, &at, &face, &modes)?;
        Ok(match probe.descent {
            None if !all => Err("too many products of variables"),
            better => Ok(better),
        })
    }

    /// Every pair of columns that share a term, where the point is flat,
    /// and whether these are all. The modes may mix such a pair with all the
    /// others. For `u*v` with `u =e= sqr(x)`, x belongs to the pair as well.
    fn coupled(
        &self,
        face: &Face,
        flat: Vec<Vec<f64>>,
        weak: Vec<geometry::Mode>,
    ) -> (Vec<Vec<f64>>, bool) {
        // The modes are orthogonal in units of the scale of each column.
        let share = |v: &[f64], j: usize| v[j] / face.scale[j].powi(2);
        let part = |modes: &[Vec<f64>]| {
            let part = |j| modes.iter().map(|v| share(v, j) * v[j]).sum::<f64>();
            (0..face.scale.len()).map(part).collect::<Vec<_>>()
        };
        // A flat direction of all columns together, such as their common
        // size, has only a small part in each pair.
        let flatness = part(&flat);
        let weak = weak.into_iter().map(|m| m.vector);
        let flat = flat.into_iter().chain(weak).collect::<Vec<_>>();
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
        if !opengams_native::precise::available()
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
    #[test]
    fn deterministic_opposite_perturbations() {
        let s = signs(5).collect::<Vec<_>>();
        assert_eq!(s[0], SQRT_2 / 2.);
        assert!(s[1] > 0. && s[2] < 0. && s[3] < 0. && s[4] > 0.);
        assert!(s.iter().all(|v| (0.5..1.).contains(&v.abs())));
        assert_eq!(ulp(-1.), f64::EPSILON);
    }
}
