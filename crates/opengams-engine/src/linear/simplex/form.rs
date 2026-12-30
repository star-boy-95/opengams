//! Map finite, one-sided and free variables into nonnegative structural
//! columns. Bound rows do not participate in row equilibration.
use crate::ast::Solve;
use crate::error::{Diagnostic, Result};
use crate::generate::Problem;

#[derive(Default)]
pub(super) struct Variable {
    pub shift: f64,
    pub terms: Vec<(usize, f64)>,
}

pub(super) struct Row {
    pub coefficients: Vec<(usize, f64)>,
    pub rhs: f64,
    pub source: Option<usize>,
    pub divisor: f64,
    pub slack: Option<usize>,
}

pub(super) struct Form {
    pub variables: Vec<Variable>,
    pub definition: Option<(usize, f64)>,
    pub scales: Vec<f64>,
    pub cost: Vec<f64>,
    pub rows: Vec<Row>,
    pub sign: f64,
}

fn objective(p: &Problem) -> Option<(usize, f64)> {
    let v = p.cols.first()?;
    if v.lo.is_finite() || v.up.is_finite() {
        return None;
    }
    let mut found = None;
    for (i, r) in p.rows.iter().enumerate() {
        if let Some(&v) = r.affine.as_ref()?.terms.get(&0) {
            if found.is_some() || r.sense != "e" || v.abs() <= 1e-12 {
                return None;
            }
            found = Some((i, v));
        }
    }
    found
}

fn equilibrate(rows: &mut [Row], cost: &[f64], upper: &[Option<f64>]) -> Vec<f64> {
    let mut entries = vec![Vec::<(usize, f64)>::new(); cost.len()];
    let mut scale = vec![1.; cost.len()];
    for (i, r) in rows.iter().enumerate() {
        for &(j, v) in &r.coefficients {
            entries[j].push((i, v));
        }
    }
    for column in &mut entries {
        if column.iter().any(|&(i, _)| rows[i].coefficients.len() > 1) {
            column.retain(|&(i, _)| rows[i].coefficients.len() > 1);
        }
    }
    for sweep in 0..=4 {
        for row in rows.iter_mut() {
            let peak = row
                .coefficients
                .iter()
                .map(|&(j, v)| v.abs() / (row.divisor * scale[j]))
                .fold(0., f64::max);
            if peak > 0. {
                row.divisor *= peak;
            }
        }
        if sweep == 4 {
            break;
        }
        for (j, entries) in entries.iter().enumerate() {
            let peak = entries
                .iter()
                .map(|&(i, v)| v.abs() / (rows[i].divisor * scale[j]))
                .fold(0., f64::max);
            if peak > 0. {
                scale[j] *= peak;
            }
        }
    }
    for (j, entries) in entries.iter().enumerate() {
        if !entries.is_empty() {
            continue;
        }
        let c = cost[j].abs();
        if let Some(b) = upper[j].filter(|&b| b > 0.) {
            scale[j] = if c * b <= 1e10 {
                1. / b
            } else {
                (1. / b).max(c / 1e6)
            };
        } else if c > 0. {
            scale[j] = c;
        }
    }
    scale
}

impl Form {
    pub fn norm(&self) -> f64 {
        self.cost.iter().map(|v| v.abs()).fold(0., f64::max)
    }
    pub fn build(p: &Problem, s: &Solve) -> Result<Option<Self>> {
        let gap = |why: &str| Diagnostic::gap(s.line, why);
        let definition = objective(p);
        let mut upper = Vec::<Option<f64>>::new();
        let mut variables = Vec::with_capacity(p.cols.len());
        for (j, v) in p.cols.iter().enumerate() {
            let mut slot = Variable::default();
            let (lo, up) = (v.lo, v.up);
            if lo > up + 1e-7 {
                return Ok(None);
            }
            if j == 0 && definition.is_some() {
                // Recovered from the objective equation after phase two.
            } else if lo >= up {
                slot.shift = if lo == up { lo } else { (lo + up) * 0.5 };
            } else if lo.is_finite() {
                slot.shift = lo;
                slot.terms.push((upper.len(), 1.));
                upper.push(up.is_finite().then_some(up - lo));
            } else if up.is_finite() {
                slot.shift = up;
                slot.terms.push((upper.len(), -1.));
                upper.push(None);
            } else {
                slot.terms
                    .extend([(upper.len(), 1.), (upper.len() + 1, -1.)]);
                upper.extend([None, None]);
            }
            variables.push(slot);
        }
        let sign = if s.maximize { -1. } else { 1. };
        let mut cost = vec![0.; upper.len()];
        let mut rows = Vec::with_capacity(p.rows.len());
        if definition.is_none() {
            for &(j, scale) in &variables
                .first()
                .ok_or_else(|| gap("missing LP objective"))?
                .terms
            {
                cost[j] = sign * scale;
            }
        }
        for (i, r) in p.rows.iter().enumerate() {
            if r.sense == "n" {
                continue;
            }
            let a = r
                .affine
                .as_ref()
                .ok_or_else(|| gap("nonlinear simplex row"))?;
            if let Some((_, c)) = definition.filter(|&(k, _)| k == i) {
                for (j, v) in a.ordered() {
                    for &(col, m) in &variables[j].terms {
                        cost[col] += (-sign / c * v) * m;
                    }
                }
                continue;
            }
            let mut rhs = r.rhs;
            let mut coefficients = vec![];
            for (j, v) in a.ordered() {
                rhs -= v * variables[j].shift;
                for &(col, m) in &variables[j].terms {
                    if v * m != 0. {
                        coefficients.push((col, v * m));
                    }
                }
            }
            if coefficients.is_empty() {
                let scale = a
                    .terms
                    .values()
                    .map(|v| v.abs())
                    .reduce(f64::max)
                    .unwrap_or(1.);
                let violation = match r.sense {
                    "g" => rhs,
                    "l" => -rhs,
                    _ => rhs.abs(),
                };
                if violation > 1e-7 * r.rhs.abs().max(1.) || scale < 1. && violation > 1e-7 * scale
                {
                    return Ok(None);
                }
                continue;
            }
            if let &[(_, v)] = coefficients.as_slice()
                && (r.sense == "g" && v > 0. && rhs <= 0. || r.sense == "l" && v < 0. && rhs >= 0.)
            {
                continue;
            }
            rows.push(Row {
                coefficients,
                rhs,
                source: Some(i),
                divisor: 1.,
                slack: None,
            });
        }
        let scales = equilibrate(&mut rows, &cost, &upper);
        for (c, &scale) in cost.iter_mut().zip(&scales) {
            *c /= scale;
        }
        for r in &mut rows {
            let original = r.source.ok_or_else(|| gap("missing simplex row index"))?;
            let sense = p.rows[original].sense;
            r.rhs /= r.divisor;
            for (j, a) in &mut r.coefficients {
                *a /= r.divisor * scales[*j];
            }
            if sense != "e" {
                let j = cost.len();
                if sense == "l" {
                    r.slack = Some(j);
                }
                r.coefficients
                    .push((j, if sense == "l" { 1. } else { -1. }));
                cost.push(0.);
            }
            if r.rhs < -1e-15 {
                r.slack = None;
                r.divisor = -r.divisor;
                r.rhs = -r.rhs;
                for (_, v) in &mut r.coefficients {
                    *v = -*v;
                }
            }
        }
        for (j, bound) in upper.into_iter().enumerate() {
            if let Some(b) = bound {
                let k = cost.len();
                cost.push(0.);
                rows.push(Row {
                    coefficients: vec![(j, 1.), (k, 1.)],
                    rhs: b * scales[j],
                    source: None,
                    divisor: 1.,
                    slack: Some(k),
                });
            }
        }
        if !cost.iter().all(|v| v.is_finite())
            || !scales.iter().all(|v| *v > 0. && v.is_finite())
            || rows.iter().any(|r| {
                !r.rhs.is_finite()
                    || !r.divisor.is_finite()
                    || r.coefficients.iter().any(|(_, v)| !v.is_finite())
            })
        {
            return Err(gap("non-finite scaled simplex problem"));
        }
        Ok(Some(Self {
            variables,
            definition,
            scales,
            cost,
            rows,
            sign,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn scale_columns_outside_the_structural_rows() {
        let mut rows = [Row {
            coefficients: vec![(0, 1e16), (1, 1e8)],
            rhs: 3.,
            source: Some(0),
            divisor: 1.,
            slack: None,
        }];
        let scales = equilibrate(
            &mut rows,
            &[0., 0., 1., 1e-12],
            &[None, None, Some(32.), None],
        );
        assert_eq!(scales, [1., 1e-8, 1. / 32., 1e-12]);
        assert_eq!(rows[0].divisor, 1e16);
    }
}
