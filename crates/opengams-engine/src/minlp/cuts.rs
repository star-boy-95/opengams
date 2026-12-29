//! Linear inequalities implied by each original row over a node's box.
//! Quadratic curvature, tangents and McCormick planes use exact arithmetic.
//! Floating point scores choose among valid inequalities only.
use super::domain::Span;
use super::form::{Atom, Curve, Form, Line, Quadratic, accumulate, small};
use num_rational::BigRational as Q;
use num_traits::{One, Signed, ToPrimitive, Zero};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Clone)]
pub(super) struct Cut {
    pub sense: &'static str,
    pub line: Line,
}

fn sign(positive: bool) -> Q {
    if positive { Q::one() } else { -Q::one() }
}

/// Eliminate the symmetric Hessian exactly, including zero pivots.
/// A semidefinite matrix with a zero diagonal has a zero row there.
fn convex(quad: &Quadratic, bounds: &[Span], positive: bool) -> bool {
    let free = |j: usize| bounds[j].lo < bounds[j].hi;
    let mut cols = BTreeSet::new();
    for (&[i, j], c) in quad {
        if !free(i) || !free(j) {
            continue;
        }
        if i == j {
            if positive != c.is_positive() {
                return false;
            }
        } else {
            cols.extend([i, j]);
        }
    }
    if cols.is_empty() {
        return true;
    }
    if cols.len() > 40 {
        return false;
    }
    let place: BTreeMap<_, _> = cols.into_iter().enumerate().map(|(i, j)| (j, i)).collect();
    let n = place.len();
    let mut matrix = vec![vec![Q::zero(); n]; n];
    for (&[i, j], c) in quad {
        if let (Some(&a), Some(&b)) = (place.get(&i), place.get(&j)) {
            let value = sign(positive) * c;
            matrix[a][b] += &value;
            matrix[b][a] += value;
        }
    }
    for k in 0..n {
        let (top, below) = matrix.split_at_mut(k + 1);
        let row = &top[k];
        if row[k].is_negative() {
            return false;
        }
        if row[k].is_zero() {
            if row[k + 1..].iter().any(|a| !a.is_zero()) {
                return false;
            }
            continue;
        }
        for (i, dst) in below.iter_mut().enumerate() {
            let j = k + 1 + i;
            if row[j].is_zero() {
                continue;
            }
            let factor = &row[j] / &row[k];
            for t in j..n {
                dst[t] -= &factor * &row[t];
                if !small(&dst[t]) {
                    return false;
                }
            }
        }
    }
    true
}

impl Line {
    fn score(&self, x: &[f64]) -> Option<f64> {
        self.a
            .iter()
            .try_fold(self.b.to_f64()?, |v, (&j, c)| Some(v + c.to_f64()? * x[j]))
    }

    fn keep_better(&mut self, candidate: Line, x: &[f64]) {
        if candidate.score(x).unwrap_or(-f64::INFINITY) > self.score(x).unwrap_or(-f64::INFINITY) {
            *self = candidate;
        }
    }
}

fn square(atom: &Atom) -> Option<&Line> {
    match atom {
        Atom::Unary(Curve::Power(2.), a) if a.affine() => Some(&a.line),
        _ => None,
    }
}

#[derive(Clone, Copy)]
enum Input<'a> {
    Column(usize),
    Expression(&'a Form),
}

pub(super) struct Relaxation<'a> {
    pub bounds: &'a [Span],
    pub point: &'a [f64],
    work: usize,
}

impl<'a> Relaxation<'a> {
    pub fn new(bounds: &'a [Span], point: &'a [f64]) -> Self {
        Self {
            bounds,
            point,
            work: 250_000,
        }
    }

    fn span(&self, input: Input<'_>) -> Option<Span> {
        match input {
            Input::Column(j) => Some(self.bounds[j]),
            Input::Expression(a) => a.range(self.bounds).ok(),
        }
    }

    fn at(&self, input: Input<'_>) -> Option<f64> {
        let a = match input {
            Input::Column(j) => return Some(self.point[j]),
            Input::Expression(a) => a,
        };
        let mut v = a.line.score(self.point)?;
        for (&[i, j], c) in &a.quad {
            v += c.to_f64()? * self.point[i] * self.point[j];
        }
        for (c, atom) in &a.atoms {
            let value = match atom {
                Atom::Unary(op, a) => {
                    let at = self.at(Input::Expression(a))?;
                    op.value(at)?.lo
                }
                Atom::Product(a, b) => {
                    self.at(Input::Expression(a))? * self.at(Input::Expression(b))?
                }
                Atom::Extremum(min, a, b) => {
                    let x = self.at(Input::Expression(a))?;
                    let y = self.at(Input::Expression(b))?;
                    if *min { x.min(y) } else { x.max(y) }
                }
            };
            v += c.to_f64()? * value;
        }
        v.is_finite().then_some(v)
    }

    fn include(&mut self, line: &mut Line, input: Input<'_>, factor: Q) -> Option<()> {
        if factor.is_zero() {
            return Some(());
        }
        match input {
            Input::Column(j) => accumulate(&mut line.a, j, factor),
            Input::Expression(f) => line.add(&self.line(f, factor.is_positive())?, &factor.abs()),
        }
    }

    fn unary(&mut self, op: Curve, input: Input<'_>, positive: bool) -> Option<Line> {
        let span = self.span(input)?;
        let at = self.at(input).unwrap_or_else(|| span.clamp(0.));
        let (b, slope) = op.plane(span, at, positive)?;
        let mut out = Line {
            b,
            ..Line::default()
        };
        self.include(&mut out, input, slope)?;
        Some(out)
    }

    fn product(&mut self, a: Input<'_>, b: Input<'_>, positive: bool) -> Option<Line> {
        let (u, v) = (self.span(a)?, self.span(b)?);
        // sign*(a-p)*(b-q) >= 0 for each of the two opposite corners.
        let corners = if positive {
            [(u.lo, v.lo), (u.hi, v.hi)]
        } else {
            [(u.lo, v.hi), (u.hi, v.lo)]
        };
        let mut best: Option<Line> = None;
        for (p, q) in corners {
            let (Some(p), Some(q)) = (Q::from_float(p), Q::from_float(q)) else {
                continue;
            };
            let mut plane = Line {
                b: -sign(positive) * &p * &q,
                ..Line::default()
            };
            if self.include(&mut plane, a, sign(positive) * q).is_none()
                || self.include(&mut plane, b, sign(positive) * p).is_none()
            {
                continue;
            }
            if let Some(old) = &mut best {
                old.keep_better(plane, self.point)
            } else {
                best = Some(plane)
            }
        }
        best
    }

    fn atom(&mut self, atom: &Atom, positive: bool) -> Option<Line> {
        use Input::Expression as E;
        let found = match atom {
            Atom::Unary(op, a) => self.unary(*op, E(a), positive),
            Atom::Product(a, b) => self.product(E(a), E(b), positive),
            Atom::Extremum(min, a, b) if *min != positive => {
                match (self.line(a, positive), self.line(b, positive)) {
                    (Some(mut first), Some(second)) => {
                        first.keep_better(second, self.point);
                        Some(first)
                    }
                    (a, b) => a.or(b),
                }
            }
            _ => None,
        };
        found.or_else(|| {
            let span = atom.range(self.bounds).ok()?;
            Some(Line {
                b: Q::from_float(if positive { span.lo } else { -span.hi })?,
                ..Line::default()
            })
        })
    }

    fn tangent(&self, quad: &Quadratic, positive: bool) -> Option<Line> {
        // Fixed coordinates must be at their fixed value. The Hessian
        // was tested only on the remaining subspace.
        let x = |j: usize| Q::from_float(self.bounds[j].clamp(self.point[j]));
        let mut out = Line::default();
        for (&[i, j], c) in quad {
            let (a, b) = (x(i)?, x(j)?);
            let weight = sign(positive) * c;
            out.b -= &weight * &a * &b;
            if !small(&out.b) {
                return None;
            }
            accumulate(&mut out.a, i, &weight * b)?;
            accumulate(&mut out.a, j, &weight * a)?;
        }
        Some(out)
    }

    /// Squares and mixed terms may only be convex together. Otherwise
    /// retain the individual squares for their sharper ranges.
    fn together(&mut self, f: &Form, positive: bool) -> Option<Line> {
        let mut squares = f
            .atoms
            .iter()
            .filter_map(|(c, atom)| Some((c, square(atom)?)))
            .peekable();
        squares.peek()?;
        if f.quad.is_empty()
            && f.atoms
                .iter()
                .all(|(c, a)| square(a).is_none() || c.is_positive() == positive)
        {
            return None;
        }
        let mut whole = f.quad.clone();
        let mut line = Line::default();
        for (c, a) in squares {
            let expanded = Form::expanded(a, a, &mut self.work)?;
            line.add(&expanded.line, &(sign(positive) * c))?;
            for (key, q) in expanded.quad {
                accumulate(&mut whole, key, q * c)?;
            }
        }
        if !convex(&whole, self.bounds, positive) {
            return None;
        }
        line.add(&self.tangent(&whole, positive)?, &Q::one())?;
        Some(line)
    }

    /// A lower bound on sign * f throughout the box.
    fn line(&mut self, f: &Form, positive: bool) -> Option<Line> {
        let size = 1 + f.line.a.len() + f.quad.len() + f.atoms.len();
        self.work = self.work.checked_sub(size)?;
        let mut out = Line::default();
        out.add(&f.line, &sign(positive))?;
        let combined = self.together(f, positive);
        if let Some(line) = &combined {
            out.add(line, &Q::one())?;
        } else if !f.quad.is_empty() {
            if convex(&f.quad, self.bounds, positive) {
                out.add(&self.tangent(&f.quad, positive)?, &Q::one())?;
            } else {
                for (&[i, j], c) in &f.quad {
                    let side = c.is_positive() == positive;
                    let line = if i == j {
                        self.unary(Curve::Power(2.), Input::Column(i), side)?
                    } else {
                        self.product(Input::Column(i), Input::Column(j), side)?
                    };
                    out.add(&line, &c.abs())?;
                }
            }
        }
        for (c, atom) in &f.atoms {
            if combined.is_some() && square(atom).is_some() {
                continue;
            }
            out.add(&self.atom(atom, c.is_positive() == positive)?, &c.abs())?;
        }
        Some(out)
    }

    pub fn add(&mut self, cuts: &mut Vec<Cut>, f: &Form, sense: &'static str, first: bool) {
        if f.affine() {
            if first {
                cuts.push(Cut {
                    sense,
                    line: f.line.clone(),
                });
            }
            return;
        }
        for positive in [true, false] {
            if (sense == "e" || sense == if positive { "l" } else { "g" })
                && let Some(line) = self.line(f, positive)
            {
                cuts.push(Cut { sense: "l", line });
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::algebra::Step::*;
    use crate::arithmetic::Op;
    use crate::generate::Column;
    use crate::minlp::domain::ANY;

    fn column() -> Column {
        Column {
            name: String::new(),
            key: vec![],
            lo: ANY.lo,
            up: ANY.hi,
            initial: 0.,
            integer: false,
        }
    }

    #[test]
    fn exact_psd_test_at_extreme_scales() {
        let small = Q::from_float(1.7e-162).unwrap();
        let quad = |factor: Q| {
            Quadratic::from([
                ([0, 0], &small * &small),
                ([1, 1], Q::one()),
                ([0, 1], factor),
            ])
        };
        assert!(convex(&quad(-&small - &small), &[ANY; 2], true));
        assert!(!convex(
            &quad(Q::from_float(-4e-162).unwrap()),
            &[ANY; 2],
            true
        ));
        assert!(convex(
            &quad(Q::from_float(-4e-162).unwrap()),
            &[Span::point(2.), ANY],
            true
        ));
    }

    #[test]
    fn squares_and_products_can_be_convex_together() {
        use crate::algebra::Step;
        let f = Form::parse(
            &[
                Step::Column(0),
                Step::Column(1),
                Binary(Op::Add),
                Function("sqr"),
                Step::Column(0),
                Step::Column(1),
                Binary(Op::Mul),
                Binary(Op::Sub),
            ],
            &[column(), column()],
            &mut 100,
        )
        .unwrap();
        let line = Relaxation::new(&[ANY; 2], &[1., 2.])
            .line(&f, true)
            .unwrap();
        assert_eq!(line.b, Q::from_integer((-7).into()));
        assert_eq!(
            line.a,
            Terms::from([
                (0, Q::from_integer(4.into())),
                (1, Q::from_integer(5.into()))
            ])
        );
    }

    use crate::minlp::form::Terms;

    #[test]
    fn product_planes_respect_both_signs_over_the_box() {
        use crate::algebra::Step;
        let f = Form::parse(
            &[Step::Column(0), Step::Column(1), Binary(Op::Mul)],
            &[column(), column()],
            &mut 100,
        )
        .unwrap();
        for positive in [false, true] {
            let bounds = [Span { lo: -2., hi: 1. }, Span { lo: -1., hi: 4. }];
            let line = Relaxation::new(&bounds, &[0.2, 0.3])
                .line(&f, positive)
                .unwrap();
            for x in [-2., 0., 1.] {
                for y in [-1., 0., 4.] {
                    assert!(line.score(&[x, y]).unwrap() <= if positive { x * y } else { -x * y });
                }
            }
        }
    }
}
