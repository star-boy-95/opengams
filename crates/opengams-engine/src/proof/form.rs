//! Separate exact polynomial coefficients from the remaining operations.
//! Integer relaxations use the exact binary inputs. Curvature checks can
//! also use the written decimals before any folding by the solver.
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::Column;
use num_rational::BigRational as Q;
use num_traits::{One, ToPrimitive, Zero};
use std::collections::BTreeMap;

pub(crate) type Terms = BTreeMap<usize, Q>;
pub(crate) type Quadratic = BTreeMap<[usize; 2], Q>;

#[derive(Clone, Debug, Default, PartialEq)]
pub(crate) struct Line {
    pub b: Q,
    pub a: Terms,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) enum Curve {
    Power(f64),
    Abs,
    Sqrt,
    Log,
    Log2,
    Log10,
    Exp,
    Cosh,
    Entropy,
    Sin,
    Cos,
}

#[derive(Debug, PartialEq)]
pub(crate) enum Atom {
    Unary(Curve, Box<Form>),
    Product(Box<Form>, Box<Form>),
    Extremum(bool, Box<Form>, Box<Form>),
}

#[derive(Debug, Default, PartialEq)]
pub(crate) struct Form {
    pub line: Line,
    pub quad: Quadratic,
    pub atoms: Vec<(Q, Atom)>,
    depth: usize,
}

// Cap both arithmetic growth and the recursive part of the proof. A row
// too expensive to relax is still checked when considering a solution.
pub(crate) fn small(q: &Q) -> bool {
    q.numer().bits().max(q.denom().bits()) <= 32_768
}

pub(crate) fn accumulate<K: Ord + Copy>(map: &mut BTreeMap<K, Q>, key: K, value: Q) -> Option<()> {
    if !value.is_zero() {
        let v = map.entry(key).or_default();
        *v += value;
        if !small(v) {
            return None;
        }
        if v.is_zero() {
            map.remove(&key);
        }
    }
    Some(())
}

impl Line {
    pub fn add(&mut self, other: &Self, factor: &Q) -> Option<()> {
        self.b += factor * &other.b;
        if !small(&self.b) {
            return None;
        }
        for (&j, v) in &other.a {
            accumulate(&mut self.a, j, factor * v)?;
        }
        Some(())
    }
}

impl Form {
    fn number(b: Q) -> Self {
        Self {
            line: Line {
                b,
                ..Line::default()
            },
            ..Self::default()
        }
    }

    pub fn affine(&self) -> bool {
        self.quad.is_empty() && self.atoms.is_empty()
    }

    fn constant(&self) -> Option<&Q> {
        (self.affine() && self.line.a.is_empty()).then_some(&self.line.b)
    }

    fn atom(atom: Atom) -> Option<Self> {
        let depth = 1 + match &atom {
            Atom::Unary(_, a) => a.depth,
            Atom::Product(a, b) | Atom::Extremum(_, a, b) => a.depth.max(b.depth),
        };
        (depth <= 24).then(|| Self {
            atoms: vec![(Q::one(), atom)],
            depth,
            ..Self::default()
        })
    }

    fn size(&self) -> usize {
        1 + self.line.a.len() + self.quad.len() + self.atoms.len()
    }
    fn add(mut self, other: Self, subtract: bool, budget: &mut usize) -> Option<Self> {
        *budget = budget.checked_sub(other.size())?;
        let sign = if subtract { -Q::one() } else { Q::one() };
        self.line.add(&other.line, &sign)?;
        for (pair, c) in other.quad {
            accumulate(&mut self.quad, pair, &sign * c)?;
        }
        self.depth = self.depth.max(other.depth);
        self.atoms
            .extend(other.atoms.into_iter().map(|(c, atom)| (c * &sign, atom)));
        Some(self)
    }

    fn scale(mut self, factor: &Q, budget: &mut usize) -> Option<Self> {
        if factor.is_zero() {
            return Some(Self::default());
        }
        if !factor.is_one() {
            *budget = budget.checked_sub(self.size())?;
            for c in std::iter::once(&mut self.line.b)
                .chain(self.line.a.values_mut())
                .chain(self.quad.values_mut())
                .chain(self.atoms.iter_mut().map(|(c, _)| c))
            {
                *c *= factor;
                if !small(c) {
                    return None;
                }
            }
        }
        Some(self)
    }

    pub fn expanded(a: &Line, b: &Line, budget: &mut usize) -> Option<Self> {
        *budget = budget.checked_sub(a.a.len().checked_mul(b.a.len())?)?;
        let mut out = Self::number(-&a.b * &b.b);
        out.line.add(a, &b.b)?;
        out.line.add(b, &a.b)?;
        for (&i, p) in &a.a {
            for (&j, q) in &b.a {
                accumulate(&mut out.quad, [i.min(j), i.max(j)], p * q)?;
            }
        }
        Some(out)
    }

    fn product(self, b: Self, budget: &mut usize) -> Option<Self> {
        if let Some(c) = self.constant() {
            return b.scale(c, budget);
        }
        if let Some(c) = b.constant() {
            return self.scale(c, budget);
        }
        if self.affine() && b.affine() {
            return Self::expanded(&self.line, &b.line, budget);
        }
        Self::atom(Atom::Product(Box::new(self), Box::new(b)))
    }

    fn power(self, power: f64, budget: &mut usize) -> Option<Self> {
        match power {
            0. => Some(Self::number(Q::one())),
            1. => Some(self),
            // Preserve a translated square for its range and inverse. It
            // can still be expanded together with other quadratic terms.
            2. if self.constant().is_some()
                || self.affine() && self.line.b.is_zero() && self.line.a.len() == 1 =>
            {
                Self::expanded(&self.line, &self.line, budget)
            }
            _ => Self::atom(Atom::Unary(Curve::Power(power), Box::new(self))),
        }
    }

    /// The caller sets one budget for the complete problem.
    pub fn parse(ops: &[Step], cols: &[Column], budget: &mut usize) -> Option<Self> {
        Self::with_numbers(ops, cols, budget, Q::from_float)
    }

    pub(crate) fn with_numbers(
        ops: &[Step],
        cols: &[Column],
        budget: &mut usize,
        number: fn(f64) -> Option<Q>,
    ) -> Option<Self> {
        *budget = budget.checked_sub(ops.len())?;
        // A discarded column might cancel before the next operation.
        // Never assume a zero value for an uncancelled occurrence.
        let mut cleaned;
        let ops = if ops.iter().any(|op| matches!(op, Step::Absent(_))) {
            cleaned = ops.to_vec();
            crate::proof::remove_additive_cancellations(&mut cleaned);
            &cleaned[..]
        } else {
            ops
        };
        let mut stack: Vec<Self> = Vec::new();
        for &step in ops {
            let item = match step {
                Step::Number(x) => Self::number(number(x)?),
                Step::Column(j) => {
                    let col = cols.get(j)?;
                    if col.lo == col.up {
                        Self::number(number(col.lo)?)
                    } else {
                        let mut v = Self::default();
                        v.line.a.insert(j, Q::one());
                        v
                    }
                }
                Step::Neg => stack.pop()?.scale(&-Q::one(), budget)?,
                Step::Function("sqr") => stack.pop()?.power(2., budget)?,
                Step::Function(name) => {
                    let op = match name {
                        "abs" => Curve::Abs,
                        "sqrt" => Curve::Sqrt,
                        "log" => Curve::Log,
                        "log2" => Curve::Log2,
                        "log10" => Curve::Log10,
                        "exp" => Curve::Exp,
                        "cosh" => Curve::Cosh,
                        "entropy" => Curve::Entropy,
                        "sin" => Curve::Sin,
                        "cos" => Curve::Cos,
                        _ => return None,
                    };
                    Self::atom(Atom::Unary(op, Box::new(stack.pop()?)))?
                }
                Step::Extremum(min) => {
                    let b = stack.pop()?;
                    Self::atom(Atom::Extremum(min, Box::new(stack.pop()?), Box::new(b)))?
                }
                Step::Binary(op) => {
                    let b = stack.pop()?;
                    let a = stack.pop()?;
                    match op {
                        Op::Add | Op::Sub => a.add(b, op == Op::Sub, budget)?,
                        Op::Mul => a.product(b, budget)?,
                        Op::Div => {
                            if let Some(divisor) = b.constant() {
                                if divisor.is_zero() {
                                    return None;
                                }
                                a.scale(&divisor.recip(), budget)?
                            } else {
                                a.product(b.power(-1., budget)?, budget)?
                            }
                        }
                        Op::Pow => {
                            let q = b.constant()?;
                            let exp = q.to_f64()?;
                            if &Q::from_float(exp)? != q {
                                return None;
                            }
                            a.power(exp, budget)?
                        }
                        _ => return None,
                    }
                }
                _ => return None,
            };
            stack.push(item);
        }
        if stack.len() != 1 {
            return None;
        }
        stack.pop()
    }

    pub fn nonlinear_in(&self, j: usize) -> bool {
        let occurs = |a: &Form| a.line.a.contains_key(&j) || a.nonlinear_in(j);
        self.quad.keys().any(|pair| pair.contains(&j))
            || self.atoms.iter().any(|(_, atom)| match atom {
                Atom::Unary(_, a) => occurs(a),
                Atom::Product(a, b) | Atom::Extremum(_, a, b) => occurs(a) || occurs(b),
            })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;

    #[test]
    fn cancellations_precede_float_conversion() {
        let form = Form::parse(
            &[
                Number(1e16),
                Number(1.),
                Binary(Op::Add),
                Number(1e16),
                Binary(Op::Sub),
            ],
            &[],
            &mut 100,
        )
        .unwrap();
        assert_eq!(form.constant(), Some(&Q::one()));
        let mut ops = vec![Number(1.)];
        ops.extend([Function("exp"); 25]);
        assert!(Form::parse(&ops, &[], &mut 100).is_none());
        assert!(Form::parse(&[Number(0.), Number(0.), Binary(Op::Div)], &[], &mut 100).is_none());
    }

    #[test]
    fn only_exactly_cancelled_discarded_columns_can_be_removed() {
        let ops = [
            Absent(3),
            Absent(3),
            Binary(Op::Sub),
            Number(2.),
            Binary(Op::Add),
            Function("sqr"),
        ];
        let f = Form::parse(&ops, &[], &mut 100).unwrap();
        assert_eq!(f.constant(), Q::from_float(4.).as_ref());
        let lost = [
            Number(1e-200),
            Number(1e-200),
            Absent(1),
            Binary(Op::Mul),
            Binary(Op::Mul),
            Function("exp"),
        ];
        assert!(Form::parse(&lost, &[], &mut 100).is_none());
        let mut budget = ops.len();
        assert!(Form::parse(&ops, &[], &mut budget).is_none());
    }
}
