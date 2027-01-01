//! Which finished rows may say something else than the equations as written.
//! Only these travel to the host in both forms.
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::Row;
use std::collections::HashSet;

/// A part of an equation. Collecting terms adds up the constants in it, so
/// their sum counts, with a bound on its rounding error.
#[derive(Clone, Copy)]
struct Part {
    constant: f64,
    error: f64,
    /// Without any variable.
    pure: bool,
}

/// Something that no constant can be taken out of.
const OPAQUE: Part = Part {
    constant: 0.,
    error: 0.,
    pure: false,
};

impl Part {
    fn new(constant: f64, error: f64, pure: bool) -> Self {
        Self {
            constant,
            error: error + constant.abs() * f64::EPSILON,
            pure,
        }
    }

    fn precise(&self) -> bool {
        self.error <= 1e-13 * self.constant.abs()
    }

    fn scaled(self, by: Self) -> Self {
        let (a, b) = (self.constant, by.constant);
        let error = a.abs() * by.error + b.abs() * self.error + self.error * by.error;
        Self::new(a * b, error, self.pure && by.pure)
    }
}

/// Whether terms may have cancelled, or been rounded by more than a few
/// units in the last place, when the row was collected.
pub(super) fn differs(row: &Row) -> bool {
    collect(&row.expression).is_none()
}

fn collect(steps: &[Step]) -> Option<()> {
    let mut seen = HashSet::new();
    let mut stack: Vec<Part> = Vec::new();
    for step in steps {
        let part = match *step {
            Step::Number(constant) => Part {
                constant,
                error: 0.,
                pure: true,
            },
            // The slopes of a variable that occurs twice are added up.
            Step::Column(j) => {
                seen.insert(j).then_some(())?;
                OPAQUE
            }
            Step::Absent(_) => return None,
            Step::Neg => {
                let a = stack.pop()?;
                Part {
                    constant: -a.constant,
                    ..a
                }
            }
            Step::Function(_) => opaque(&[stack.pop()?])?,
            Step::SmoothMin(_) => {
                let parts = [stack.pop()?, stack.pop()?, stack.pop()?];
                opaque(&parts)?
            }
            Step::Extremum(_) => opaque(&[stack.pop()?, stack.pop()?])?,
            Step::Binary(op) => {
                let (b, a) = (stack.pop()?, stack.pop()?);
                match op {
                    Op::Add | Op::Sub => {
                        let c = if op == Op::Sub {
                            -b.constant
                        } else {
                            b.constant
                        };
                        let sum = Part::new(a.constant + c, a.error + b.error, a.pure && b.pure);
                        sum.precise().then_some(sum)?
                    }
                    Op::Mul if a.pure || b.pure => a.scaled(b),
                    Op::Div if b.pure => {
                        let by = 1. / b.constant;
                        let error = (b.error * by.abs() + f64::EPSILON) * by.abs();
                        a.scaled(Part::new(by, error, true))
                    }
                    _ => opaque(&[a, b])?,
                }
            }
        };
        stack.push(part);
    }
    stack.last()?.constant.is_finite().then_some(())
}

/// None if the function has only constants. Its value may be rounded.
fn opaque(parts: &[Part]) -> Option<Part> {
    (!parts.iter().all(|p| p.pure)).then_some(OPAQUE)
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, Output, run};

    /// The rows of the equations that are sent as written.
    fn sent(equations: &str) -> Vec<bool> {
        let source = format!(
            "scalar big /1e16/, p /0.1/, q /3/; set i /1*3/; parameter c(i) /1 0.3, 2 5, 3 7/;
            variables x, y, u(i), z; equations o, e, f; o.. z =e= x + y; {equations}
            x.up = 1; y.up = 1; u.up(i) = 1; model m /all/; solve m using nlp max z;"
        );
        let out = run(&Job {
            source,
            options: Options {
                output: Output::Detailed,
                ..Default::default()
            },
        });
        let rows = out["solves"][0]["problem"]["rows"].as_array();
        let rows = rows.unwrap_or_else(|| panic!("{out}"));
        rows[1..].iter().map(|r| r["written"].is_array()).collect()
    }

    #[test]
    fn only_rows_that_lose_something_are_sent_as_written() {
        for (equations, expected) in [
            // Ordinary data: products and sums of positive numbers.
            (
                "e.. sum(i, c(i)*(1 + p)*u(i)) =l= 4*q; f.. 2*(x + 1)/q =l= 5;",
                [false, false],
            ),
            (
                "e.. sqr(x) + exp(y) =l= 9; f.. x*y - 2 =l= 3;",
                [false, false],
            ),
            // Constants, slopes and variables that cancel.
            (
                "e.. x =l= (big + 1) - big; f.. y =l= 0.3 - 3*p;",
                [true, true],
            ),
            (
                "e.. (big + 1)*x - big*x + y =l= 1; f.. u('1') - u('1') + y =l= 1;",
                [true, true],
            ),
            // A function of constants alone.
            ("e.. sin(q)*x =l= 1; f.. sin(q*x) =l= 1;", [true, false]),
        ] {
            assert_eq!(sent(equations), expected, "{equations}");
        }
    }
}
