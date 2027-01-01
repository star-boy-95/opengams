//! Evaluate the generated rows and the written equations independently.
//! Search probes require both checks. A failed final check can still
//! report a finite iterate, without certifying a solution.
use super::{Diagnostic, Primal, Problem, Result, System, TOL, compile};
use crate::proof::{RowLimits, uncertainty};
use crate::tape::enclosure;
use std::borrow::Cow;

pub(super) struct Inspection {
    pub at: Primal,
    pub written: Result<bool>,
    pub collected: bool,
}

fn bounded<'a>(p: &Problem, x: &'a [f64]) -> Option<Cow<'a, [f64]>> {
    if x.len() != p.cols.len() {
        return None;
    }
    let mut point = Cow::Borrowed(x);
    for (j, (&a, v)) in x.iter().zip(&p.cols).enumerate() {
        if !a.is_finite() || v.lo > v.up {
            return None;
        }
        let limit = a.max(v.lo).min(v.up);
        let distance = (limit - a).abs();
        if distance > TOL {
            if distance > 1e-9 * limit.abs().max(a.abs()) {
                return None;
            }
            point.to_mut()[j] = limit;
        }
    }
    Some(point)
}

pub(crate) fn levels(p: &Problem, x: &[f64]) -> Vec<f64> {
    p.rows
        .iter()
        .map(|r| r.residual(x).map_or(crate::arithmetic::UNDF, |v| v + r.rhs))
        .collect()
}

impl System {
    pub(super) fn primal(&mut self, p: &Problem, x: &[f64]) -> Result<Primal> {
        let Some(check) = self.inspect(p, x)? else {
            return Err(Diagnostic::gap(
                self.line,
                "nonlinear solution violates a bound",
            ));
        };
        if !check.collected || !check.written? {
            return Err(Diagnostic::gap(
                self.line,
                "unverified nonlinear trial point",
            ));
        }
        Ok(check.at)
    }

    pub(super) fn inspect(&mut self, p: &Problem, x: &[f64]) -> Result<Option<Inspection>> {
        let Some(point) = bounded(p, x) else {
            return Ok(None);
        };
        let mut check = self.at_point(p, x)?;
        // Relative tolerance beyond a large bound can encompass an
        // appreciable distance. Check again exactly on the bound.
        if let Cow::Owned(on_bound) = point {
            let other = self.at_point(p, &on_bound)?;
            check.collected &= other.collected;
            check.written = check.written.and_then(|a| other.written.map(|b| a && b));
        }
        Ok(Some(check))
    }

    fn at_point(&mut self, p: &Problem, x: &[f64]) -> Result<Inspection> {
        let values = self.residuals(x)?;
        let mut jac = vec![0.; self.problem.jacobian.len()];
        if !self.graph.jacobian(x, &mut jac) || jac.iter().any(|g| !g.is_finite()) {
            return Err(Diagnostic::gap(self.line, "undefined solution derivative"));
        }
        let mut norms = vec![0f64; values.len()];
        for (&[i, _], &g) in self.problem.jacobian.iter().zip(&jac) {
            let i = i as usize;
            norms[i] = norms[i].max(g.abs());
        }
        let folded = self.graph.enclosures(x).ok_or_else(|| {
            Diagnostic::gap(self.line, "cannot enclose collected nonlinear residuals")
        })?;
        let mut tolerances = Vec::with_capacity(values.len());
        let mut levels = Vec::with_capacity(p.rows.len());
        let mut i = 0;
        let mut written = Ok(true);
        let mut collected = true;
        for r in &p.rows {
            if r.sense == "n" {
                let original = crate::mcp::gradient::value_enclosure(&r.expression, x)
                    .or_else(|| crate::proof::written_range(p, r, x));
                if original.is_none() && !crate::proof::defined_affine(&r.expression) {
                    return Err(Diagnostic::gap(r.line, "undefined original free row"));
                }
                let mut free = compile(x.len(), [r], r.line)?;
                let mut v = [0.];
                if !free.constraints(x, &mut v)
                    || !v[0].is_finite()
                    || free.enclosures(x).is_none()
                    || (r.affine.is_none()
                        && crate::mcp::gradient::value_enclosure(&r.folded, x).is_none()
                        && enclosure::original(&r.folded, x).is_none())
                {
                    return Err(Diagnostic::gap(r.line, "undefined free row"));
                }
                // A fixed row may have a finite value and a singular
                // derivative. The reference reports an undefined level.
                levels.push(r.residual(x).map_or(crate::arithmetic::UNDF, |v| v + r.rhs));
                continue;
            }
            let unknown = || Diagnostic::gap(r.line, "cannot enclose nonlinear row activity");
            let at = r.evaluate(x).ok_or_else(unknown)?;
            let limits = RowLimits::new(p, r, &at, x, TOL).ok_or_else(unknown)?;
            // Coefficient changes are checked separately and never earn
            // the relative allowance used for a primal residual.
            let norm = norms[i];
            tolerances.push(if norm > 0. && norm < 1. {
                TOL * norm
            } else {
                TOL
            });
            let large = 1e-13
                * limits
                    .peak
                    .max(uncertainty::peak(r, x).ok_or_else(unknown)?)
                > TOL;
            written = written.and_then(|prior| {
                let interval = match crate::mcp::gradient::value_enclosure(&r.expression, x) {
                    Some(fast) if limits.holds(fast) => fast,
                    _ => crate::proof::written_range(p, r, x).ok_or_else(|| {
                        Diagnostic::gap(r.line, "cannot enclose original nonlinear residual")
                    })?,
                };
                let tested = if large {
                    uncertainty::interval(r, x).ok_or_else(unknown)?
                } else {
                    [at.value; 2]
                };
                Ok(prior && limits.holds(interval) && limits.holds(tested))
            });
            // Retain both outward enclosures even when ordinary floating
            // evaluation loses the last digits of a large term.
            collected &= limits.holds(folded[i]) && (large || limits.holds([values[i]; 2]));
            if r.affine.is_none() {
                let tree = match crate::mcp::gradient::value_enclosure(&r.folded, x) {
                    Some(fast) if limits.holds(fast) => fast,
                    _ => enclosure::original(&r.folded, x).ok_or_else(unknown)?,
                };
                collected &= limits.holds(tree);
            }
            levels.push(at.value + r.rhs);
            i += 1;
        }
        if levels
            .iter()
            .zip(&p.rows)
            .any(|(v, r)| !v.is_finite() && !(v.is_nan() && r.sense == "n"))
        {
            return Err(Diagnostic::gap(self.line, "non-finite equation level"));
        }
        Ok(Inspection {
            at: Primal {
                levels,
                tolerances,
                values,
                jac,
                norms,
            },
            written,
            collected,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::generate::Column;

    #[test]
    fn large_bound_tolerance_requires_a_second_check_on_the_boundary() {
        let p = Problem {
            cols: vec![Column {
                name: "x".into(),
                key: vec![],
                lo: -1e12,
                up: 1e12,
                initial: 0.,
                integer: false,
            }],
            ..Problem::default()
        };
        for sign in [-1., 1.] {
            assert_eq!(
                bounded(&p, &[sign * (1e12 + 500.)]).unwrap().as_ref(),
                &[sign * 1e12]
            );
            assert!(bounded(&p, &[sign * (1e12 + 2000.)]).is_none());
        }
        assert!(bounded(&p, &[f64::NAN]).is_none());
        assert!(bounded(&p, &[]).is_none());
        assert!(matches!(bounded(&p, &[1.]), Some(Cow::Borrowed(_))));
    }
}
