//! Whether an equation is convex or concave wherever its columns may be, by
//! rules on its expression alone. Then the slopes at one point bound the
//! function everywhere, also where the optimum is not unique.
//!
//! A sum of convex functions is convex, and so is exp of one. The logarithm
//! of a sum of exponentials needs more: a positive function is log-convex if
//! its logarithm is convex. Sums, products and positive powers of such
//! functions are log-convex again. Whatever has no rule here is unknown.
use super::{Candidate, Problem};
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::Row;

/// What is certain about a function. Every field may be false although the
/// property holds.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
struct Shape {
    convex: bool,
    concave: bool,
    /// Never below zero, and never zero.
    nonnegative: bool,
    positive: bool,
    /// The logarithm is convex or concave. Only for positive functions.
    log_convex: bool,
    log_concave: bool,
    constant: Option<f64>,
}

impl Shape {
    fn number(v: f64) -> Self {
        if !v.is_finite() {
            return Self::default();
        }
        Self {
            convex: true,
            concave: true,
            nonnegative: v >= 0.,
            positive: v > 0.,
            log_convex: v > 0.,
            log_concave: v > 0.,
            constant: Some(v),
        }
    }

    fn column(lo: f64, up: f64) -> Self {
        if lo == up {
            return Self::number(lo);
        }
        Self {
            convex: true,
            concave: true,
            nonnegative: lo >= 0.,
            positive: lo > 0.,
            ..Self::default()
        }
        .complete()
    }

    fn affine(self) -> bool {
        self.convex && self.concave
    }

    /// The properties that follow from the others.
    fn complete(mut self) -> Self {
        self.log_concave |= self.concave && self.positive;
        self.convex |= self.log_convex;
        self.nonnegative |= self.positive;
        self
    }

    fn negative(self) -> Self {
        if let Some(v) = self.constant {
            return Self::number(-v);
        }
        Self {
            convex: self.concave,
            concave: self.convex,
            ..Self::default()
        }
    }

    fn plus(self, b: Self) -> Self {
        match (self.constant, b.constant) {
            (Some(a), Some(b)) => return Self::number(a + b),
            (Some(0.), None) => return b,
            (None, Some(0.)) => return self,
            _ => {}
        }
        Self {
            convex: self.convex && b.convex,
            concave: self.concave && b.concave,
            nonnegative: self.nonnegative && b.nonnegative,
            positive: self.positive && b.nonnegative || self.nonnegative && b.positive,
            log_convex: self.log_convex && b.log_convex,
            ..Self::default()
        }
        .complete()
    }

    fn times(self, b: Self) -> Self {
        match (self.constant, b.constant) {
            (Some(a), Some(b)) => return Self::number(a * b),
            (Some(a), None) => return b.scaled(a),
            (None, Some(a)) => return self.scaled(a),
            _ => {}
        }
        let positive = self.positive && b.positive;
        Self {
            nonnegative: self.nonnegative && b.nonnegative,
            positive,
            log_convex: positive && self.log_convex && b.log_convex,
            log_concave: positive && self.log_concave && b.log_concave,
            ..Self::default()
        }
        .complete()
    }

    fn scaled(self, by: f64) -> Self {
        if by > 0. && by.is_finite() {
            self
        } else if by < 0. && by.is_finite() {
            self.negative()
        } else if by == 0. {
            Self::number(0.)
        } else {
            Self::default()
        }
    }

    fn inverse(self) -> Self {
        if let Some(v) = self.constant {
            return if v == 0. {
                Self::default()
            } else {
                Self::number(1. / v)
            };
        }
        self.power(-1.)
    }

    /// This function to a fixed power.
    fn power(self, by: f64) -> Self {
        if let Some(v) = self.constant {
            return Self::number(v.powf(by));
        }
        if by == 1. {
            return self;
        }
        let mut shape = Self::default();
        if self.positive {
            shape.positive = true;
            (shape.log_convex, shape.log_concave) = if by >= 0. {
                (self.log_convex, self.log_concave)
            } else {
                (self.log_concave, self.log_convex)
            };
        }
        if self.nonnegative && by > 0. {
            shape.nonnegative = true;
            shape.convex = by >= 1. && self.convex;
            shape.concave = by <= 1. && self.concave;
        }
        if by > 0. && by % 2. == 0. {
            shape.nonnegative = true;
            shape.convex |= self.affine();
        }
        shape.complete()
    }

    fn exp(self) -> Self {
        if let Some(v) = self.constant {
            return Self::number(v.exp());
        }
        Self {
            positive: true,
            log_convex: self.convex,
            log_concave: self.concave,
            ..Self::default()
        }
        .complete()
    }

    fn log(self) -> Self {
        match self.constant {
            Some(v) if v > 0. => Self::number(v.ln()),
            None if self.positive => Self {
                convex: self.log_convex,
                concave: self.log_concave,
                ..Self::default()
            },
            _ => Self::default(),
        }
    }
}

fn shape(p: &Problem, steps: &[Step]) -> Option<Shape> {
    let mut stack = Vec::new();
    for &step in steps {
        let result = match step {
            Step::Number(v) => Shape::number(v),
            Step::Column(j) => Shape::column(p.cols[j].lo, p.cols[j].up),
            Step::Neg => stack.pop().map(Shape::negative)?,
            Step::Function(name) => {
                let u: Shape = stack.pop()?;
                match name {
                    "exp" => u.exp(),
                    "log" => u.log(),
                    "sqr" => u.power(2.),
                    "sqrt" => u.power(0.5),
                    _ => return None,
                }
            }
            Step::Binary(op) => {
                let b: Shape = stack.pop()?;
                let a: Shape = stack.pop()?;
                match op {
                    Op::Add => a.plus(b),
                    Op::Sub => a.plus(b.negative()),
                    Op::Mul => a.times(b),
                    Op::Div => a.times(b.inverse()),
                    Op::Pow => a.power(b.constant?),
                    _ => return None,
                }
            }
            _ => return None,
        };
        stack.push(result);
    }
    (stack.len() == 1).then(|| stack[0])
}

/// Whether the Lagrangian with the prices of the candidate is convex on the
/// whole range of the columns. An equation has to bend the way of its price,
/// so that it can only add to the bound.
pub(super) fn convex(p: &Problem, c: &Candidate) -> bool {
    let rows = p.rows.iter().filter(|r| r.sense != "n");
    rows.zip(&c.multipliers)
        .all(|(row, &price)| price == 0. || row.affine.is_some() || bends(p, row, price > 0.))
}

/// Whether the row is convex, or concave if not `up`, on the range of its columns.
pub(super) fn bends(p: &Problem, row: &Row, up: bool) -> bool {
    shape(p, &row.folded).is_some_and(|s| if up { s.convex } else { s.concave })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, run};

    /// The shape of the equation o.
    fn of(expression: &str) -> [bool; 2] {
        let (p, _) = crate::nonlinear::tests::generated(&format!(
            "variables u,v,x,w,f,z; x.lo=0; w.lo=0.1; f.fx=-2; equation o; o.. {expression}=e=z;"
        ));
        let s = shape(&p, &p.rows[0].folded).unwrap_or_default();
        [s.convex, s.concave]
    }

    #[test]
    fn only_expressions_with_a_known_shape_are_convex_or_concave() {
        for (expression, convex, concave) in [
            ("log(0.5*exp(u)+0.5*exp(v))", true, false),
            ("u-log(exp(u)/3+exp(2*u-v+1))", false, true),
            ("log((exp(u)+exp(v))*exp(w))", true, false),
            ("log(1+sqr(u))", false, false),
            ("log(exp(u)-exp(v))", false, false),
            ("log(exp(u)+w)", false, false),
            ("log(w)+log(w+x)", false, true),
            ("log(x)", false, false),
            ("exp(sqr(u)+exp(v))", true, false),
            ("exp(-sqr(u))", false, false),
            ("exp(u)*exp(v)/w", true, false),
            ("exp(u)*w", false, false),
            ("f*exp(u)", false, true),
            ("u*v", false, false),
            ("sqr(u-v)", true, false),
            ("sqr(sqr(u)-1)", false, false),
            ("sqr(sqr(u)+1)", true, false),
            ("x**0.5+w**(-2)", false, false),
            ("w**(-2)+x**1.5", true, false),
            ("sqrt(x)*2", false, true),
            ("1/exp(u)", true, false),
            ("power(u,3)", false, false),
            ("sin(u)", false, false),
        ] {
            assert_eq!(of(expression), [convex, concave], "{expression}");
        }
    }

    #[test]
    fn a_convex_optimum_need_not_be_unique() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        // The dual of an entropy model does not change if all of its prices
        // rise together. The second model has no optimum.
        let best = 0.4 * 0.8f64.ln() + 0.6 * 1.2f64.ln();
        for (body, want) in [
            ("0.4*u+0.6*v-log(0.5*exp(u)+0.5*exp(v))", Some(best)),
            ("0.4*u+0.7*v-log(0.5*exp(u)+0.5*exp(v))", None),
        ] {
            for solver in ["ipopt", "auto"] {
                let out = run(&Job {
                    source: format!(
                        "variables u,v,z; equation o; o.. z=e={body}; model m/all/;
                         option nlp={solver}; option iterlim=500; solve m maximizing z using nlp;"
                    ),
                    ..Default::default()
                });
                let solve = &out["solves"][0];
                assert_eq!(solve["model_status"] == 2, want.is_some(), "{out}");
                if let Some(want) = want {
                    let z = solve["objective"].as_f64().unwrap();
                    assert!((z - want).abs() < 1e-9, "{z}");
                }
            }
        }
    }
}
