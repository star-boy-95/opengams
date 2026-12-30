//! Reversing a refusal requires an independent solver verdict, agreement
//! at the auglag point and positive curvature. The corroborating backend
//! never supplies a replacement solution or prices to the caller.
use super::{
    Bounds, Clock, Model, Problem, Solution, TOL, curvature,
    units::{Retry, Scale, Sizes, large_units},
    verify,
};
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::ast::Solve;
use crate::generate::residual::ulp;

fn verdict(result: Solution, n: usize, left: i32, clock: &Clock) -> Option<(Vec<f64>, i32)> {
    (matches!(result.model_status, 1 | 2)
        && result.solve_status == 1
        && (0..=left).contains(&result.iterations)
        && !clock.expired()
        && result.primal.len() == n
        && result.primal.iter().all(|v| v.is_finite()))
    .then_some((result.primal, result.iterations))
}

/// An absolute stopping tolerance cannot corroborate a tiny objective.
/// Require a second checked solve in smaller objective units, charging
/// both attempts to the same iteration and wall-clock budgets.
fn independent(
    p: &mut Problem,
    s: &Solve,
    clock: &Clock,
    limit: i32,
    near_bound: bool,
) -> Option<(Vec<f64>, i32)> {
    let run = |p: &mut Problem, left: i32| {
        clock.limit(p, left)?;
        use crate::nonlinear::Attempt;
        match crate::nonlinear::solve_from(p, s, false, None, near_bound).ok()? {
            Attempt::Final(result) | Attempt::Flat(result) => {
                let (x, used) = verdict(result, p.cols.len(), left, clock)?;
                Some((x, used, false))
            }
            Attempt::Rescale { first, .. } => {
                let (x, used) = verdict(first, p.cols.len(), left, clock)?;
                Some((x, used, true))
            }
            _ => None,
        }
    };
    let (x, used, pending) = run(p, limit)?;
    let model = Model::new(p, s.maximize);
    let mut scaled = Retry::new(&model, &x, Sizes::new(), Scale::AfterSolve)?;
    if !scaled.scaled() {
        return (!pending).then_some((x, used));
    }
    let (y, extra, false) = run(&mut scaled.p, limit - used)? else {
        return None;
    };
    Some((scaled.restore(y)?, used + extra))
}

pub(crate) fn smooth(p: &Problem) -> bool {
    !p.rows.iter().flat_map(|r| &r.folded).any(|s| {
        matches!(
            s,
            Step::Extremum(_)
                | Step::SmoothMin(_)
                | Step::Binary(Op::Atan2 | Op::SignPow)
                | Step::Function("abs" | "sllog10" | "slrec")
        )
    })
}

impl Model<'_> {
    fn same_point(&self, x: &[f64], y: &[f64]) -> Option<bool> {
        if x.len() != y.len() {
            return Some(false);
        }
        for (j, v) in self.p.cols.iter().enumerate().skip(1) {
            let (a, b) = (x[j], y[j]);
            let rounding = TOL.min(8. * ulp(v.initial.abs().max(1.)));
            let tol = rounding.max(TOL * a.abs().max(b.abs()));
            if (a - b).abs() > tol
                || (a <= v.lo + tol) != (b <= v.lo + tol)
                || (a >= v.up - tol) != (b >= v.up - tol)
            {
                return Some(false);
            }
        }
        for r in &self.p.rows {
            if curvature::active(r, x)? != curvature::active(r, y)? {
                return Some(false);
            }
        }
        Some(true)
    }

    /// When no independent backend is installed, require convergence
    /// from two distinct starts, away from the candidate itself.
    fn distinct_starts(&self, candidate: &Solution, sizes: &mut Sizes) -> Option<Vec<Vec<f64>>> {
        let x = &candidate.primal;
        sizes.extend(self.balance_units(x, &candidate.duals)?);
        for &j in &self.bounds.free {
            if x[j] != 0. && x[j].abs() < 0.01 {
                sizes.entry(j).or_insert(x[j].abs());
            }
        }
        let scaled = Retry::new(self, x, sizes.clone(), Scale::Original)?;
        let b = Bounds::new(&scaled.p.cols, true);
        let point = scaled.p.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
        let mut moved = b.nudge(&point, 0.5, false);
        for (&j, &scale) in sizes.iter() {
            moved[j] *= scale;
        }
        let origin = self
            .p
            .cols
            .iter()
            .map(|v| v.initial.max(v.lo).min(v.up))
            .collect::<Vec<_>>();
        let starts = [moved, origin]
            .into_iter()
            .map(|y| {
                x.iter()
                    .zip(y)
                    .map(|(a, b)| (a + b) * 0.5)
                    .collect::<Vec<_>>()
            })
            .collect::<Vec<_>>();
        self.bounds
            .free
            .iter()
            .any(|&j| starts[0][j] != starts[1][j])
            .then_some(starts)
    }

    pub(super) fn confirm(
        &self,
        mut candidate: Solution,
        clock: &Clock,
        limit: i32,
        s: &Solve,
    ) -> Option<Solution> {
        let x = &candidate.primal;
        let mut sizes = large_units(self.p, x, 1);
        // The built-in solver is the second opinion on IPOPT and is
        // always there. The reverse needs the library.
        let builtin = candidate.solver == "ipopt";
        let independent_available = builtin || opengams_native::nonlinear::available();
        let starts = if independent_available {
            vec![x.clone()]
        } else {
            self.distinct_starts(&candidate, &mut sizes)?
        };
        for start in starts {
            let left = limit - candidate.iterations;
            if left <= 0 || clock.expired() {
                return None;
            }
            let scale = if independent_available {
                Scale::Original
            } else {
                Scale::Start
            };
            let mut check = Retry::new(self, &start, sizes.clone(), scale)?;
            let (other, used) = if builtin {
                clock.limit(&mut check.p, left)?;
                let result = super::probe(&check.p, s).ok()?;
                verdict(result, x.len(), left, clock)?
            } else if independent_available {
                // Match the registry's independent confirmation step.
                // No automatic solver selection, recursion or fallback.
                let near_bound = check
                    .p
                    .cols
                    .iter()
                    .zip(&candidate.reduced)
                    .any(|(v, &cost)| {
                        v.lo < v.up
                            && (cost != 0. || v.lo < v.initial && v.initial < v.up)
                            && (v.initial - v.lo).min(v.up - v.initial) < 0.01
                    });
                independent(&mut check.p, s, clock, left.min(3000), near_bound)?
            } else {
                let mut m = check.solver(self)?;
                let out = m.run(clock, left)?;
                verdict(m.finish(out, clock, s.line).ok()?, x.len(), left, clock)?
            };
            candidate.iterations += used;
            let y = check.restore(other)?;
            if !verify::supports(self.p, &y)
                || !verify::unchanged(self.p, &y, true, s.line).ok()?
                || self.improves(&y, x, TOL)?
                || self.improves(x, &y, TOL)?
                || !self.same_point(x, &y)?
            {
                return None;
            }
        }
        (self.curvature(x, clock, s.line)? && !clock.expired()).then_some(candidate)
    }
}
