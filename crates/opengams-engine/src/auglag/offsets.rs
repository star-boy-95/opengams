//! Subtract large fixed terms before search. Rewrite nonlinear operands
//! with the original variable plus its offset so their derivatives and
//! domain are unchanged. Restore levels only after verification.
use super::{Problem, TOL, sum, verify};
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::error::{Diagnostic, Result};
use crate::results::Solution;
use num_rational::BigRational as Q;
use num_traits::ToPrimitive;

pub(crate) struct Offsets {
    pub p: Problem,
    shifted: Vec<Option<f64>>,
}

fn translate(ops: &[Step], shifted: &[Option<f64>]) -> Vec<Step> {
    let mut result = Vec::with_capacity(ops.len());
    for &op in ops {
        result.push(op);
        if let Step::Column(j) = op
            && let Some(v) = shifted[j]
        {
            result.extend([Step::Number(v), Step::Binary(Op::Add)]);
        }
    }
    result
}

impl Offsets {
    pub(crate) fn new(p: &Problem) -> Result<Option<Self>> {
        let mut shifted = vec![None; p.cols.len()];
        for a in p.rows.iter().filter_map(|r| r.affine.as_ref()) {
            for (j, c) in a.ordered() {
                let col = &p.cols[j];
                if j != 0 && col.lo == col.up && 1e-13 * (c * col.lo).abs() > TOL {
                    shifted[j] = Some(col.lo);
                }
            }
        }
        if shifted.iter().all(Option::is_none) {
            return Ok(None);
        }
        let mut model = p.clone();
        let fixed: Vec<_> = p
            .cols
            .iter()
            .map(|v| if v.lo == v.up { v.lo } else { 0. })
            .collect();
        for (v, offset) in model.cols.iter_mut().zip(&shifted) {
            if offset.is_some() {
                v.lo = 0.;
                v.up = 0.;
                v.initial = 0.;
            }
        }
        for (r, original) in model.rows.iter_mut().zip(&p.rows) {
            r.expression = translate(&original.expression, &shifted);
            if let Some(a) = &mut r.affine {
                if !a.terms.keys().any(|&j| shifted[j].is_some()) {
                    continue;
                }
                let unknown = || Diagnostic::gap(r.line, "cannot enclose large fixed offset");
                let constant = original.middle(&fixed).ok_or_else(unknown)?;
                let mut rhs = -Q::from_float(constant).ok_or_else(unknown)?;
                for (j, c) in a.ordered().filter(|&(j, _)| shifted[j].is_none()) {
                    rhs += Q::from_float(c).ok_or_else(unknown)?
                        * Q::from_float(fixed[j]).ok_or_else(unknown)?;
                }
                r.rhs = rhs.to_f64().filter(|v| v.is_finite()).ok_or_else(unknown)?;
                a.constant = -r.rhs;
            } else {
                r.folded = translate(&original.folded, &shifted);
            }
        }
        Ok(Some(Self { p: model, shifted }))
    }

    /// Both solvers check their translated problem first. A successful
    /// status also requires the written rows at the original point.
    pub(crate) fn restore(&self, p: &Problem, result: &mut Solution, line: usize) -> Result<()> {
        if result.primal.is_empty() {
            return Ok(());
        }
        for (x, offset) in result.primal.iter_mut().zip(&self.shifted) {
            if let Some(v) = offset {
                *x = *v;
            }
        }
        for (level, row) in result.levels.iter_mut().zip(&p.rows) {
            if let Some(a) = &row.affine
                && a.terms.keys().any(|&j| self.shifted[j].is_some())
            {
                *level = sum(a.ordered().map(|(j, c)| c * result.primal[j]));
                if !level.is_finite() {
                    return Err(Diagnostic::gap(
                        row.line,
                        "non-finite restored equation activity",
                    ));
                }
            }
        }
        if matches!(result.model_status, 2 | 3 | 5)
            && (verify::restored(p, &result.primal, result.model_status == 5) != Some(true)
                || !verify::unchanged(p, &result.primal, result.model_status == 2, line)?)
        {
            result.model_status = 7;
            result.solve_status = 4;
        }
        Ok(())
    }
}
