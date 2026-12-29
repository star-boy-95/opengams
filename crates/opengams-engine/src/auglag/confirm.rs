//! Reversing a refusal requires an independent solver verdict, agreement
//! at the auglag point and positive curvature. The corroborating backend
//! never supplies a replacement solution or prices to the caller.
use super::{
    Bounds, Clock, Model, Solution, TOL, curvature,
    units::{Retry, Sizes, large_units},
    verify,
};
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::ast::Solve;
use crate::generate::residual::ulp;

impl Model<'_> {
    pub(super) fn smooth(&self) -> bool {
        !self.p.rows.iter().flat_map(|r| &r.folded).any(|s| {
            matches!(
                s,
                Step::Extremum(_)
                    | Step::SmoothMin(_)
                    | Step::Binary(Op::Atan2 | Op::SignPow)
                    | Step::Function("abs" | "sllog10" | "slrec")
            )
        })
    }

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
        let scaled = Retry::new(self, x, sizes.clone(), false)?;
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
        let mut sizes = large_units(self.p, x);
        let independent = opengams_native::nonlinear::available();
        let starts = if independent {
            vec![x.clone()]
        } else {
            self.distinct_starts(&candidate, &mut sizes)?
        };
        for start in starts {
            let left = limit - candidate.iterations;
            if left <= 0 || clock.expired() {
                return None;
            }
            let mut check = Retry::new(self, &start, sizes.clone(), !independent)?;
            let other = if independent {
                // Match the registry's independent confirmation step.
                // No automatic solver selection, recursion or fallback.
                // Near a bound the reference disables bound relaxation
                // and sets the interior push and barrier to machine
                // epsilon. The native interface here has only the default
                // and local-polish settings. Neither can corroborate that
                // warm start, so keep the original refusal.
                if check
                    .p
                    .cols
                    .iter()
                    .zip(&candidate.reduced)
                    .any(|(v, &cost)| {
                        v.lo < v.up
                            && (cost != 0. || v.lo < v.initial && v.initial < v.up)
                            && (v.initial - v.lo).min(v.up - v.initial) < 0.01
                    })
                {
                    return None;
                }
                let seconds = clock.seconds - clock.started.elapsed().as_secs_f64();
                if seconds <= 0. {
                    return None;
                }
                check
                    .p
                    .options
                    .insert("iterlim".into(), f64::from(left.min(3000)));
                check.p.options.insert("reslim".into(), seconds);
                crate::nonlinear::solve(&check.p, s, false, None).ok()?
            } else {
                let mut m = Model::new(&check.p, self.sign < 0.);
                let out = m.run(clock, left)?;
                m.finish(out, clock, s.line).ok()?
            };
            candidate.iterations = candidate.iterations.saturating_add(other.iterations);
            if !matches!(other.model_status, 1 | 2)
                || other.solve_status != 1
                || other.iterations > left
                || clock.expired()
                || other.primal.len() != x.len()
            {
                return None;
            }
            let y = check.restore(other.primal)?;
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
