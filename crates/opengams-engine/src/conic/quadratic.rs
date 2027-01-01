//! Quadratic polynomials with rational coefficients. Fixed columns are
//! replaced by their values, so a product with one is linear.
use super::refused;
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::error::Result;
use crate::generate::{Problem, Row};
use crate::proof::decimal;
use crate::proof::form::{Atom, Curve, Form, Line, accumulate};
use crate::rational::Q;
use num_traits::{One, ToPrimitive, Zero};
use std::collections::BTreeMap;

pub(super) type Pairs = BTreeMap<[usize; 2], Q>;

/// How the coefficients compare with the row as written.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub(super) enum Reading {
    Exact,
    /// Equal up to the last digits of irrational numbers.
    Faithful,
    /// A proof cannot rest on them.
    Rounded,
}

/// The coefficient of [i, j] belongs to x(i)*x(j), with i <= j.
#[derive(Clone, Debug, Default, PartialEq)]
pub(super) struct Poly {
    pub constant: Q,
    pub linear: BTreeMap<usize, Q>,
    pub quadratic: Pairs,
}

const BUDGET: usize = 10_000_000;

/// The row as written, unless it has an irrational number.
fn exact(r: &Row, cols: &[crate::generate::Column]) -> Option<Form> {
    let form = Form::with_numbers(&r.expression, cols, &mut BUDGET.clone(), decimal)?;
    let quadratic = |a: &Atom| {
        matches!(a, Atom::Unary(Curve::Power(2.), a) if a.affine())
            || matches!(a, Atom::Product(a, b) if a.affine() && b.affine())
    };
    form.atoms.iter().all(|(_, a)| quadratic(a)).then_some(form)
}

impl Poly {
    pub fn column(j: usize, slope: f64) -> Self {
        Self {
            linear: Q::from_float(slope).map(|q| (j, q)).into_iter().collect(),
            ..Self::default()
        }
    }

    pub fn uses(&self, j: usize) -> bool {
        self.linear.contains_key(&j) || self.curved_in(j)
    }

    pub fn curved_in(&self, j: usize) -> bool {
        self.quadratic.keys().any(|pair| pair.contains(&j))
    }

    pub fn scaled(mut self, factor: &Q) -> Self {
        self.constant *= factor;
        for c in self.linear.values_mut().chain(self.quadratic.values_mut()) {
            *c *= factor;
        }
        self
    }

    /// Add factor times the other polynomial.
    pub fn add(&mut self, other: &Self, factor: &Q) -> Option<()> {
        self.constant += factor * &other.constant;
        for (&j, c) in &other.linear {
            accumulate(&mut self.linear, j, factor * c)?;
        }
        for (&pair, c) in &other.quadratic {
            accumulate(&mut self.quadratic, pair, factor * c)?;
        }
        Some(())
    }

    pub fn value(&self, x: &[f64]) -> Option<Q> {
        let at = |j: usize| Q::from_float(*x.get(j)?);
        let mut sum = self.constant.clone();
        for (&j, c) in &self.linear {
            sum += c * at(j)?;
        }
        for (&[i, j], c) in &self.quadratic {
            sum += c * at(i)? * at(j)?;
        }
        Some(sum)
    }

    /// The size of the largest term at a point.
    fn size(&self, x: &[f64]) -> Option<f64> {
        let mut size = self.constant.to_f64()?.abs().max(1.);
        for (&j, c) in &self.linear {
            size = size.max((c.to_f64()? * x[j]).abs());
        }
        for (&[i, j], c) in &self.quadratic {
            size = size.max((c.to_f64()? * x[i] * x[j]).abs());
        }
        Some(size)
    }

    /// Whether a row with irrational numbers was read as written, up to
    /// the last digits. Two different polynomials differ almost anywhere,
    /// so a few points show it.
    fn faithful(&self, p: &Problem, r: &Row, bounds: &[(f64, f64)]) -> Option<bool> {
        for k in 1..4 {
            let x: Vec<_> = bounds
                .iter()
                .enumerate()
                .map(|(j, &(lo, up))| {
                    let at = ((j + 1) as f64 * 0.618_033_988 + k as f64 * 0.414_213_562).fract();
                    (k as f64 * (at + 0.1)).max(lo).min(up)
                })
                .collect();
            let value = self.value(&x)?.to_f64()?;
            let room = 1e-12 * self.size(&x)?;
            let [lo, up] = crate::proof::written_range(p, r, &x)?;
            if !(lo >= value - room && up <= value + room) {
                return Some(false);
            }
        }
        Some(true)
    }

    pub fn read(p: &Problem, r: &Row, bounds: &[(f64, f64)]) -> Result<(Self, Reading)> {
        let extreme = || {
            refused(format!(
                "Clarabel cannot represent extreme quadratic scaling in equation {}",
                r.name
            ))
        };
        let none = |&(lo, up): &(f64, f64)| crate::generate::Column {
            lo,
            up,
            ..crate::generate::Column::default()
        };
        let cols: Vec<_> = bounds.iter().map(none).collect();
        // A sum of numbers is exact only as written. The solver itself
        // needs some value for an irrational number.
        let written = exact(r, &cols);
        let rounded = written.is_none();
        let form = written
            .or_else(|| {
                let Some(a) = &r.affine else {
                    return Form::with_numbers(&r.folded, &cols, &mut BUDGET.clone(), decimal);
                };
                let mut line = Line {
                    b: decimal(a.constant)?,
                    a: BTreeMap::new(),
                };
                for (&j, &c) in &a.terms {
                    line.a.insert(j, decimal(c)?);
                }
                let mut form = Form::default();
                form.line = line;
                Some(form)
            })
            .ok_or_else(|| unsupported(r))?;
        let mut out = Self {
            constant: form.line.b,
            ..Self::default()
        };
        for (j, c) in form.line.a {
            let (lo, up) = bounds[j];
            if lo == up {
                out.constant += c * decimal(lo).ok_or_else(extreme)?;
            } else {
                accumulate(&mut out.linear, j, c).ok_or_else(extreme)?;
            }
        }
        out.quadratic = form.quad;
        for (c, atom) in form.atoms {
            let square = match atom {
                Atom::Unary(Curve::Power(2.), a) if a.affine() => {
                    Form::expanded(&a.line, &a.line, &mut BUDGET.clone())
                }
                Atom::Product(a, b) if a.affine() && b.affine() => {
                    Form::expanded(&a.line, &b.line, &mut BUDGET.clone())
                }
                _ => None,
            }
            .ok_or_else(|| unsupported(r))?;
            let square = Self {
                constant: square.line.b,
                linear: square.line.a,
                quadratic: square.quad,
            };
            out.add(&square, &c).ok_or_else(extreme)?;
        }
        let reading = if !rounded {
            Reading::Exact
        } else if out.faithful(p, r, bounds) == Some(true) {
            Reading::Faithful
        } else {
            Reading::Rounded
        };
        Ok((out, reading))
    }
}

/// Name the first operation that no quadratic model can contain.
fn unsupported(r: &Row) -> crate::error::Diagnostic {
    let name = &r.name;
    let mut power = None;
    // Whether each operand contains a column.
    let mut varies: Vec<bool> = Vec::new();
    for (k, op) in r.folded.iter().enumerate() {
        let operands = varies.split_off(varies.len().saturating_sub(op.arity()));
        if matches!(op, Step::Binary(Op::Div)) && operands.last() == Some(&true) {
            return refused(format!(
                "Clarabel does not support division by a variable expression in equation {name}"
            ));
        }
        varies.push(matches!(op, Step::Column(_) | Step::Absent(_)) || operands.contains(&true));
        let found = match op {
            Step::Function("sqr") => continue,
            Step::Function(f) => *f,
            Step::Extremum(min) => {
                if *min {
                    "min"
                } else {
                    "max"
                }
            }
            Step::Binary(Op::Pow) => {
                if let Some(Step::Number(n)) = k.checked_sub(1).map(|k| &r.folded[k])
                    && ![0., 1., 2.].contains(n)
                {
                    power = power.or(Some(*n));
                }
                continue;
            }
            _ => continue,
        };
        return refused(format!(
            "Clarabel only supports linear/quadratic expressions; unsupported op '{found}' in equation {name}"
        ));
    }
    refused(match power {
        Some(n) => format!(
            "Clarabel only supports quadratic powers (exponent 2), got exponent {} in equation {name}",
            crate::arithmetic::repr(n)
        ),
        None => format!(
            "Clarabel only supports linear and quadratic expressions (degree > 2 in equation {name})"
        ),
    })
}

/// Twice the coefficients, as the lower and upper part of a Hessian row.
pub(super) fn hessian(pairs: &Pairs) -> BTreeMap<usize, BTreeMap<usize, Q>> {
    let mut rows = BTreeMap::<usize, BTreeMap<usize, Q>>::new();
    let two = Q::one() + Q::one();
    for (&[i, j], c) in pairs {
        if c.is_zero() {
            continue;
        }
        if i == j {
            rows.entry(i).or_default().insert(i, &two * c);
        } else {
            rows.entry(i).or_default().insert(j, c.clone());
            rows.entry(j).or_default().insert(i, c.clone());
        }
    }
    rows
}
