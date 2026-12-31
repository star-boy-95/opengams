//! A solution between two binary64 numbers. In units of 1 a level of 1e12
//! has steps of 1e-4, so no point that a solver can report meets an
//! equation to 1e-6, though the solution is known to the last digit. Here
//! every level is a sum of two numbers, the level to report and a rest
//! below its last digit. The equations as written have to hold at that sum,
//! within the same tolerance as ever. So the reported point is a solution
//! rounded to binary64, and equations without a solution have none.
use super::newton;
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::{Column, Problem, Row, residual::ulp};
use std::borrow::Cow;

/// Steps of the refinement. Each one gains several digits.
const STEPS: usize = 12;
/// Below this size a step changes no digit of the rest that counts.
const DONE: f64 = 1e-24;
/// Rounding up to this part of the tolerance is left to the usual check.
const FINE: f64 = 0.1;

pub(crate) struct Between {
    /// The levels to report.
    pub x: Vec<f64>,
    /// What is missing to the solution, at most half of the last digit.
    rest: Vec<f64>,
}

/// The row with every column j read as column j plus rest[j].
fn read_at(r: &Row, rest: &[f64]) -> Vec<Step> {
    let mut ops = Vec::with_capacity(3 * r.expression.len());
    for &step in &r.expression {
        ops.push(step);
        if let Step::Column(j) = step
            && rest[j] != 0.
        {
            ops.extend([Step::Number(rest[j]), Step::Binary(Op::Add)]);
        }
    }
    ops
}

impl Between {
    pub(crate) fn plain(x: Vec<f64>) -> Self {
        let rest = Vec::new();
        Self { x, rest }
    }

    /// Whether the levels alone do not show that this is a solution.
    pub(crate) fn refined(&self) -> bool {
        !self.rest.is_empty()
    }

    /// The equation levels at the solution.
    pub(crate) fn levels(&self, p: &Problem) -> Vec<f64> {
        let model = self.model(p);
        let precise = |r: &Row| r.middle(&self.x).filter(|_| self.refined());
        let each = model.rows.iter().map(|r| {
            let at = precise(r).or_else(|| r.residual(&self.x).ok());
            at.map_or(crate::arithmetic::UNDF, |v| v + r.rhs)
        });
        each.collect()
    }

    /// The model whose written rows have their value at the solution when
    /// they are read at the reported levels. Any check applies to it.
    pub(crate) fn model<'a>(&self, p: &'a Problem) -> Cow<'a, Problem> {
        if self.rest.is_empty() {
            return Cow::Borrowed(p);
        }
        let mut q = p.clone();
        for r in &mut q.rows {
            r.expression = read_at(r, &self.rest);
        }
        Cow::Owned(q)
    }

    /// Whether the solution itself, not only its rounded levels, keeps to
    /// the bounds.
    pub(crate) fn inside(&self, p: &Problem, room: f64) -> bool {
        let mut each = p.cols.iter().zip(self.x.iter().zip(&self.rest));
        each.all(|(v, (x, e))| (v.lo - x) - e <= room && (x - v.up) + e <= room)
    }

    /// The columns whose solution lies outside of a bound, with this bound.
    pub(crate) fn outside(&self, p: &Problem) -> Vec<(usize, f64)> {
        let each = p.cols.iter().zip(self.x.iter().zip(&self.rest)).enumerate();
        let bound = |(j, (v, (x, e))): (usize, (&Column, (&f64, &f64)))| {
            if (v.lo - x) - e > 0. {
                Some((j, v.lo))
            } else {
                ((x - v.up) + e > 0.).then_some((j, v.up))
            }
        };
        each.filter_map(bound).collect()
    }

    /// Move by a step. The sum of both numbers has no rounding above the
    /// last digit of the rest.
    fn advance(&mut self, j: usize, step: f64) {
        let (a, b) = (self.x[j], self.rest[j] + step);
        let sum = a + b;
        let back = sum - a;
        self.rest[j] = (a - (sum - back)) + (b - back);
        self.x[j] = sum;
    }

    fn residuals(&self, rows: &[&Row]) -> Option<Vec<f64>> {
        let each = rows.iter().map(|r| {
            let ops = read_at(r, &self.rest);
            let [lo, hi] = crate::tape::enclosure::original(&ops, &self.x)
                .or_else(|| crate::proof::affine_enclosure(&ops, &self.x))?;
            Some(lo * 0.5 + hi * 0.5)
        });
        each.collect()
    }
}

/// Whether the last digits of the levels alone can move a row by a good
/// part of its tolerance.
fn coarse(p: &Problem, rows: &[&Row], x: &[f64]) -> bool {
    rows.iter().any(|r| {
        r.evaluate(x).is_some_and(|at| {
            let free = at
                .gradient
                .iter()
                .filter(|(j, _)| p.cols[**j].lo != p.cols[**j].up);
            let (moves, slope) = free.fold((0., 0f64), |(sum, most), (&j, g)| {
                (sum + g.abs() * ulp(x[j]), most.max(g.abs()))
            });
            moves > FINE * super::TOL * slope.min(1.)
        })
    })
}

/// The solution of the equations next to x, if x can miss them by rounding
/// alone. Columns with equal bounds stay. `near` is the longest way there,
/// relative to the levels. The caller checks the result.
pub(crate) fn beside(
    p: &Problem,
    rows: &[&Row],
    line: usize,
    x: &[f64],
    near: f64,
) -> Option<Between> {
    if !opengams_native::precise::available()
        || x.len() != p.cols.len()
        || !x.iter().all(|v| v.is_finite())
        || !coarse(p, rows, x)
    {
        return None;
    }
    // Equations that repeat each other have only the damped steps.
    [false, true]
        .into_iter()
        .find_map(|damped| refine(p, rows, line, x, near, damped))
}

fn refine(
    p: &Problem,
    rows: &[&Row],
    line: usize,
    x: &[f64],
    near: f64,
    damped: bool,
) -> Option<Between> {
    let steps = newton::Steps::new(p, rows, line, x, damped)?;
    let mut at = Between {
        x: x.to_vec(),
        rest: vec![0.; x.len()],
    };
    let mut last = f64::INFINITY;
    for _ in 0..STEPS {
        let step = steps.from(&at.residuals(rows)?)?;
        let each = step.iter().zip(steps.sizes());
        let size = each.map(|((_, d), v)| d.abs() / v).fold(0., f64::max);
        if size > near {
            return None;
        }
        // Rounding of the matrix can stop the gain, not turn it around.
        if size > 0.5 * last {
            break;
        }
        for (j, d) in step {
            at.advance(j, d);
        }
        if size <= DONE {
            break;
        }
        last = size;
    }
    at.x.iter()
        .chain(&at.rest)
        .all(|v| v.is_finite())
        .then_some(at)
}

/// The point itself if `holds` accepts it, or else the solution beside it.
/// `room` is how far it may be outside the bounds.
pub(crate) fn settled(
    p: &Problem,
    x: &[f64],
    line: usize,
    near: f64,
    room: f64,
    holds: impl Fn(&Problem, &[f64]) -> bool,
) -> Option<Between> {
    if holds(p, x) {
        return Some(Between::plain(x.to_vec()));
    }
    hidden(p, x, line, near, room, holds)
}

/// The solution beside a point that is none itself.
pub(crate) fn hidden(
    p: &Problem,
    x: &[f64],
    line: usize,
    near: f64,
    room: f64,
    holds: impl Fn(&Problem, &[f64]) -> bool,
) -> Option<Between> {
    let rows: Vec<_> = p.rows.iter().filter(|r| r.sense == "e").collect();
    let at = beside(p, &rows, line, x, near)?;
    (at.inside(p, room) && holds(&at.model(p), &at.x)).then_some(at)
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::Value;

    fn solve(source: &str) -> Option<Vec<Value>> {
        (opengams_native::nonlinear::available() && opengams_native::precise::available()).then(
            || {
                let out = run(&Job {
                    source: source.into(),
                    ..Job::default()
                });
                out["solves"].as_array().unwrap().clone()
            },
        )
    }

    #[test]
    fn a_solution_counts_where_the_last_digit_is_above_the_tolerance() {
        let program = |unit: &str, option: &str| {
            format!(
                "{option} set i /1*3/; alias(i,j); parameter d(i) /1 251.3,2 52.7,3 170.1/, a(i,j);
                 a(i,j)=0.1+0.07*mod(ord(i)*ord(j),4); scalar u /{unit}/; option reslim=8;
                 variables x(i),z; equations b(i),o; x.l(i)=u; o.. z =e= 1;
                 b(i).. x(i) =e= sum(j,a(i,j)*x(j)**0.99*u**0.01)+d(i)*u;
                 model c /b/, n /b,o/, m /b.x/; solve c using cns;
                 x.l(i)=u; solve n using nlp min z; x.l(i)=u; solve m using mcp;"
            )
        };
        let Some(small) = solve(&program("1", "")) else {
            return;
        };
        // A solver that the program names gets no help from Newton's method.
        let named = "option cns=ipopt, nlp=ipopt, mcp=ipopt;";
        for (unit, option) in [
            (1e-3, ""),
            (1e3, ""),
            (1e6, ""),
            (1e9, ""),
            (1e6, named),
            (1e9, named),
        ] {
            let large = solve(&program(&format!("{unit:e}"), option)).unwrap();
            for (k, status) in [(0, 16), (1, 2), (2, 1)] {
                assert_eq!(small[k]["model_status"], status);
                assert_eq!(large[k]["model_status"], status, "{unit} {:?}", large[k]);
                let levels = |s: &Value| {
                    let each = s["primal"].as_array().unwrap().iter();
                    each.filter_map(Value::as_f64)
                        .filter(|v| *v != 1.)
                        .collect::<Vec<_>>()
                };
                let (one, all) = (levels(&small[k]), levels(&large[k]));
                assert_eq!((one.len(), all.len()), (3, 3));
                for (one, x) in one.iter().zip(&all) {
                    assert!((x / unit / one - 1.).abs() < 1e-8, "{unit} {one} {x}");
                }
            }
        }
    }

    #[test]
    fn a_contradiction_below_the_last_digit_is_not_confirmed() {
        // The levels cannot show it: their last digit is 5e-4. The second
        // pair also has no slope across the contradiction.
        for rows in [
            "a.. x+y =e= 2513*u; b.. x+y =e= 2513*u+0.002;",
            "a.. x+y =e= 2513*u; b.. sqr(x+y) =e= sqr(2513*u)*(1+1e-13);",
            "a.. x-y =e= 0; b.. sqr(x-y) =e= -0.01;",
        ] {
            let Some(out) = solve(&format!(
                "scalar u /1e9/; variables x,y; equations a,b; x.l=2*u; y.l=u; option reslim=8;
                 {rows} model c /a,b/, m /a.x,b.y/; solve c using cns; x.l=2*u; y.l=u;
                 solve m using mcp;"
            )) else {
                return;
            };
            for s in &out {
                let status = s["model_status"].as_i64().unwrap();
                assert!(![1, 2, 16].contains(&status), "{rows} {s}");
            }
        }
    }

    #[test]
    fn the_solution_itself_has_to_keep_to_the_bounds() {
        use super::Between;
        let p = super::newton::tests::problem(
            "positive variable x; equation e; e.. x =e= 1; model test /all/;",
            "cns",
        );
        let at = |rest: f64| Between {
            x: vec![0.],
            rest: vec![rest],
        };
        assert!(at(1e-30).inside(&p, 0.) && !at(-1e-30).inside(&p, 0.));
    }
}
