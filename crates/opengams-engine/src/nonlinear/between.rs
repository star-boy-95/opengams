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
/// Steps up to this size have found the solution, whatever is left.
const FOUND: f64 = 1e-12;
/// What the numbers of an equation can be off by, in last digits of the sum
/// of its terms, if equations that repeat each other are to agree.
const DIGITS: f64 = 8.;
/// Rounds to share out a rest, one for each part of the model that repeats
/// an equation of its own.
const SHARES: usize = 10;
/// Rounding up to this part of the tolerance is left to the usual check.
const FINE: f64 = 0.1;

#[derive(Clone)]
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
        // The exact value costs much more than the plain one. Plain levels do
        // not need it.
        let each = model.rows.iter().map(|r| {
            let exact = if self.refined() {
                r.middle(&self.x)
            } else {
                None
            };
            let at = exact.or_else(|| r.residual(&self.x).ok());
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
    let full = refine(p, rows, line, x, near, false, false);
    if full.as_ref().is_some_and(|(_, size)| *size <= FOUND) {
        return full.map(|(at, _)| at);
    }
    let damped = refine(p, rows, line, x, near, true, false);
    let met = |(at, size): &(Between, f64)| {
        let miss = at.residuals(rows).filter(|_| *size <= FOUND);
        miss.is_some_and(|miss| miss.iter().all(|r| r.abs() <= super::TOL))
    };
    // The rows count by their slopes. A price of 0.01 beside a quantity of
    // 1e15 then hides all other columns of its row, which the terms do not.
    // The terms in turn hide a small one beside large ones.
    if !damped.as_ref().is_some_and(met)
        && let Some((at, _)) = refine(p, rows, line, x, near, true, true).filter(met)
        // Beside 1e13 a level of -1e-11 is not as good as zero.
        && at.outside(p).is_empty()
    {
        return Some(at);
    }
    let (Some(full), Some(damped)) = (&full, &damped) else {
        return full.or(damped).map(|(at, _)| at);
    };
    let holds = |at: &Between| {
        let miss = at.residuals(rows);
        miss.is_some_and(|miss| miss.iter().all(|r| r.abs() <= super::TOL))
    };
    let at = if damped_first(holds(&full.0), holds(&damped.0), damped.1) {
        &damped.0
    } else {
        &full.0
    };
    Some(at.clone())
}

/// Damped steps that are still on their way can be anywhere, and where they
/// end the equations can still miss. Full steps that fell a little short can
/// be at the solution all the same.
fn damped_first(full_holds: bool, damped_holds: bool, last: f64) -> bool {
    if full_holds == damped_holds {
        last <= FOUND
    } else {
        damped_holds
    }
}

/// The point that the steps lead to, and the size of the last one.
fn refine(
    p: &Problem,
    rows: &[&Row],
    line: usize,
    x: &[f64],
    near: f64,
    damped: bool,
    by_terms: bool,
) -> Option<(Between, f64)> {
    let steps = newton::Steps::new(p, rows, line, x, damped, by_terms)?;
    let mut at = Between {
        x: x.to_vec(),
        rest: vec![0.; x.len()],
    };
    let size = at.approach(rows, &steps, near, None)?;
    if size <= FOUND && !steps.square() {
        at = at.shared(rows, &steps, near).unwrap_or(at);
    }
    at.finite().then_some((at, size))
}

impl Between {
    fn finite(&self) -> bool {
        self.x.iter().chain(&self.rest).all(|v| v.is_finite())
    }

    /// Follow the steps until they gain nothing, to where the equations
    /// miss by `aim`. The size of the last step that did gain.
    fn approach(
        &mut self,
        rows: &[&Row],
        steps: &newton::Steps,
        near: f64,
        aim: Option<&[f64]>,
    ) -> Option<f64> {
        let mut last = f64::INFINITY;
        for _ in 0..STEPS {
            let mut miss = self.residuals(rows)?;
            for (r, t) in miss.iter_mut().zip(aim.unwrap_or_default()) {
                *r -= t;
            }
            let step = steps.from(&miss)?;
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
                self.advance(j, d);
            }
            last = size;
            if size <= DONE {
                break;
            }
        }
        Some(last)
    }

    /// Without a fixed price level, or with one and every market kept, one
    /// equation of an economy repeats the others, but only up to the rounding
    /// of its data. In large units that rest is above the tolerance, and the
    /// steps leave it in the largest equations. Every equation can take a few last digits of its
    /// own terms instead, a price equation as well as a market. The point is
    /// then the solution of a model whose numbers differ in the last digit.
    /// None if that is not enough: such equations contradict each other.
    fn shared(&self, rows: &[&Row], steps: &newton::Steps, near: f64) -> Option<Self> {
        let mut miss = self.residuals(rows)?;
        if miss.iter().all(|r| r.abs() <= super::TOL) {
            return None;
        }
        let digits: Vec<_> = rows
            .iter()
            .map(|r| {
                let at = r.evaluate(&self.x)?;
                let terms = at.gradient.iter().map(|(&j, g)| (g * self.x[j]).abs());
                Some(f64::EPSILON * terms.sum::<f64>())
            })
            .collect::<Option<_>>()?;
        let mut at = Self {
            x: self.x.clone(),
            rest: self.rest.clone(),
        };
        let mut aim = vec![0.; rows.len()];
        for _ in 0..SHARES {
            let left: Vec<_> = miss.iter().zip(&aim).map(|(r, t)| r - t).collect();
            // What such steps leave is orthogonal to every slope, so it
            // tells how the equations repeat each other.
            let weights = steps.repeated(&left);
            let total: f64 = weights.iter().zip(&left).map(|(n, r)| n * r).sum();
            let room = |k: f64, d: f64| (k * d).min(0.5 * super::TOL);
            let share = |k: f64| -> f64 {
                let each = weights.iter().zip(&digits);
                each.map(|(n, &d)| n.abs() * room(k, d)).sum()
            };
            let mut each = std::iter::successors(Some(1.), |k| Some(2. * k));
            let k = each
                .by_ref()
                .take_while(|&k| k <= DIGITS)
                .find(|&k| share(k) >= total)?;
            let part = total / share(k);
            for ((t, n), &d) in aim.iter_mut().zip(&weights).zip(&digits) {
                if *n != 0. {
                    *t += part * room(k, d) * n.signum();
                }
            }
            at.approach(rows, steps, near, Some(&aim))?;
            miss = at.residuals(rows)?;
            let fits = |(r, d): (&f64, &f64)| r.abs() <= super::TOL.min(DIGITS * d);
            if at.finite() && miss.iter().zip(&digits).all(fits) {
                return Some(at);
            }
        }
        None
    }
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

    /// Three closed countries without a fixed price. Incomes leak by a part.
    fn countries(model: &str, leak: f64) -> String {
        format!(
            "set r/1*3/, i/1*8/, f/lab,cap/; alias(i,j); option seed=1, reslim=20;
             parameters io(r,i,j),va(r,i),sh(r,f,i),x0(r,i),d0(r,i),e0(r,f),tax(i);
             va(r,i)=1e9*uniform(5,50); io(r,i,j)=uniform(0,0.3/card(i)); tax(i)=0.1$(ord(i)=1);
             x0(r,i)=va(r,i)/(1-tax(i)-sum(j,io(r,j,i)));
             d0(r,i)=x0(r,i)-sum(j,io(r,i,j)*x0(r,j));
             sh(r,'lab',i)=uniform(0.3,0.8); sh(r,'cap',i)=1-sh(r,'lab',i);
             e0(r,f)=sum(i,sh(r,f,i)*va(r,i));
             positive variables p(r,i),w(r,f),x(r,i),y(r); variable z;
             equations mk,fm,zp,inc,o;
             p.lo(r,i)=1e-6; w.lo(r,f)=1e-6; p.l(r,i)=2; w.l(r,f)=2; x.l(r,i)=x0(r,i);
             y.l(r)=2*sum(i,d0(r,i));
             mk(r,i).. x(r,i)=e=sum(j,io(r,i,j)*x(r,j))+d0(r,i)/sum(j,d0(r,j))*y(r)/p(r,i);
             fm(r,f).. e0(r,f)=e=sum(i,sh(r,f,i)*va(r,i)/x0(r,i)*x(r,i)
                 *(w(r,'lab')**sh(r,'lab',i)*w(r,'cap')**sh(r,'cap',i))/w(r,f));
             zp(r,i).. p(r,i)*(1-tax(i))=e=sum(j,io(r,j,i)*p(r,j))
                 +va(r,i)/x0(r,i)*w(r,'lab')**sh(r,'lab',i)*w(r,'cap')**sh(r,'cap',i);
             inc(r).. y(r)*(1+{leak:e})=e=sum(f,w(r,f)*e0(r,f))+sum(i,tax(i)*p(r,i)*x(r,i));
             o.. z=e=1; e0(r,'cap')=1.25*e0(r,'cap'); model c/{model};"
        )
    }

    #[test]
    fn economies_without_a_fixed_price_are_solved_in_large_units() {
        // Each country repeats an equation, up to the rounding of its data.
        // That is more than 1e-6 here, whatever the prices are.
        let names = "mk,fm,zp,inc";
        for (model, status) in [
            (format!("{names}/; solve c using cns"), 16),
            (format!("{names},o/; solve c using nlp min z"), 2),
            ("mk.p,fm.w,zp.x,inc.y/; solve c using mcp".into(), 1),
        ] {
            let Some(out) = solve(&countries(&model, 0.)) else {
                return;
            };
            assert_eq!(out[0]["model_status"], status, "{model}");
        }
        // A leak a thousand times as large as the rounding is none.
        for model in ["/; solve c using cns", ",o/; solve c using nlp min z"] {
            let out = solve(&countries(&format!("{names}{model}"), 1e-12)).unwrap();
            let status = out[0]["model_status"].as_i64().unwrap();
            assert!(![1, 2, 16].contains(&status), "{model} {status}");
        }
    }

    #[test]
    fn the_point_that_holds_goes_first() {
        use super::damped_first;
        // Arrived or not, a point that misses gives way to one that holds.
        assert!(!damped_first(true, false, 0.) && damped_first(false, true, 1.));
        // Otherwise the damped steps count if they have arrived.
        for holds in [true, false] {
            assert!(damped_first(holds, holds, 0.) && !damped_first(holds, holds, 1e-6));
        }
    }

    #[test]
    fn a_fixed_price_may_leave_every_market_in_the_model() {
        // One equation more than free columns. The full steps end at the
        // least squares, where the largest markets miss by more than 1e-6.
        let fixed = "mk,fm,zp,inc,o/; w.fx('1','lab')=1; w.fx('2','lab')=1; w.fx('3','lab')=1;";
        for option in ["", "option nlp=ipopt;"] {
            for (leak, right) in [(0., true), (1e-12, false)] {
                let model = format!("{fixed} {option} solve c using nlp min z");
                let Some(out) = solve(&countries(&model, leak)) else {
                    return;
                };
                let status = &out[0]["model_status"];
                assert_eq!(*status == 2, right, "{option} {leak} {status}");
            }
        }
    }

    #[test]
    fn one_equation_too_many_has_to_hold_like_all_others() {
        // The last equation contradicts the others by 0.012, a small part of
        // its terms. With a fixed objective only the equations count.
        for (off, right) in [("", true), ("+0.012", false)] {
            for option in ["", "option nlp=ipopt;"] {
                let Some(out) = solve(&format!(
                    "variables z,x,y; equations o,a,b,c; x.l=1e10; y.l=1e10; o.. z=e=1;
                     a.. 2*x+y=e=1e11; b.. x-y=e=2e10; c.. 3*x=e=1.2e11{off}; model m/all/;
                     {option} solve m using nlp min z;"
                )) else {
                    return;
                };
                let status = &out[0]["model_status"];
                assert_eq!(*status == 2, right, "{off} {option} {status}");
            }
        }
    }

    #[test]
    fn a_small_price_beside_a_large_quantity_hides_no_other_column() {
        // The last equation follows from the others. The slope of p is 1e9
        // times that of x or y, which looked like columns left open.
        let model = "variables z,x,y,t,q,p; equations a,b,c,d,e; z.fx=0; x.l=7211102.55;
             t.l=2; t.lo=0.001; y.l=6e6; y.lo=0; q.l=4.97e15; p.l=0.0066; p.lo=0;
             a.. 5*sqr(x)+13*power(t,3)+20*sqr(y)+16*q*p=e=1508000000000104;
             b.. 3*sqr(x)+2*sqr(y)+4*q*p=e=3.6e14; c.. 4*sqr(x)-5*sqr(y)=e=2.8e13;
             d.. 4*power(t,3)=e=32;
             e.. -4*sqr(x)-power(t,3)-4*sqr(y)-4*q*p=e=-484000000000008; model m/all/;";
        for (solve_it, status) in [
            ("option cns=ipopt; solve m using cns;", 16),
            ("option nlp=ipopt; solve m using nlp min z;", 2),
        ] {
            let Some(out) = solve(&format!("{model} {solve_it}")) else {
                return;
            };
            assert_eq!(out[0]["model_status"], status, "{}", out[0]);
        }
    }

    #[test]
    fn a_small_term_beside_large_ones_is_not_hidden() {
        // Weighed by the terms alone, y*p and t would not count.
        let Some(out) = solve(
            "variables z,x,s,y,p,t; equations a,b,c,d,e; z.fx=0; x.l=2901173.62; s.l=14108.69;
             s.lo=0.001; y.l=90.09; y.lo=0; p.l=1; t.l=2.648;
             a.. -3*sqr(x)+5*sqr(t)=e=-25199999999965;
             b.. -3*sqr(x)-2*power(s,3)-3*y*p=e=-30800000000270; c.. -4*y*p+3*sqr(t)=e=-339;
             d.. -7*sqr(x)+3*y*p+9*sqr(t)=e=-58799999999667;
             e.. sqr(x)+5*y*p-5*sqr(t)=e=8400000000415; model m/all/; solve m using nlp min z;",
        ) else {
            return;
        };
        assert_eq!(out[0]["model_status"], 2, "{}", out[0]);
    }

    #[test]
    fn a_fixed_objective_leaves_no_equation_a_part_of_its_terms() {
        // The last equation contradicts the others by 1e-5. From these starts
        // IPOPT accepts a point that misses it by 6e-6, and 1e-9 of the terms
        // would allow 0.4.
        for (last, right) in [("-359999778", true), ("-359999778.00001", false)] {
            for start in ["x.l=1.2e7; y.l=22.2;", "x.l=4e7; y.l=74;"] {
                let Some(out) = solve(&format!(
                    "variables z,x,y,p; equations a,b,c; {start} p.fx=1; z.fx=0;
                     a.. -4*x*p=e=-1.6e8; b.. -x*p+3*y=e=-39999778;
                     c.. -9*x*p+3*y=e={last}; model m/all/; option nlp=ipopt;
                     solve m using nlp min z;"
                )) else {
                    return;
                };
                let status = &out[0]["model_status"];
                assert_eq!(*status == 2, right, "{last} {start} {status}");
            }
        }
    }

    #[test]
    fn a_contradiction_that_auglag_accepts_is_none_either() {
        // Twice the first equation misses the second by 10. The model has no
        // free objective and fixed columns are constants, so auglag gets it.
        for (right, status) in [("1220148669186048", 2), ("1220148669186058", 7)] {
            let Some(out) = solve(&format!(
                "variables z,p,g,x; equations o,a,b; p.fx=1; g.fx=29686813949952;
                 x.l=32109175504896; o.. z=e=1; a.. 19*x+g=e=639761148542976;
                 b.. -38*x*p=e=-{right}; model m/all/; m.holdfixed=1;
                 option nlp=auglag; solve m using nlp min z;"
            )) else {
                return;
            };
            assert_eq!(out[0]["solver"], "auglag", "{}", out[0]);
            assert_eq!(out[0]["model_status"], status, "{}", out[0]);
        }
    }

    #[test]
    fn a_fixed_column_stays_where_the_equations_are_checked() {
        // IPOPT gets more equations than free columns and moves p by 1e-11.
        // With p = 1 the last two contradict each other.
        for fixed in ["p.fx=1;", "p.lo=1; p.up=1;"] {
            for (off, right) in [("", true), ("+10", false)] {
                for option in ["", "option nlp=ipopt;"] {
                    let Some(out) = solve(&format!(
                        "variables z,x,y,p; equations o,a,b,c; x.l=1e12; y.l=1e12; {fixed}
                         o.. z=e=1; a.. x=e=1e12; b.. y=e=x*p; c.. y=e=1e12{off};
                         model m/all/; {option} solve m using nlp min z;"
                    )) else {
                        return;
                    };
                    let status = &out[0]["model_status"];
                    assert_eq!(*status == 2, right, "{fixed} {off} {option} {status}");
                }
            }
        }
    }

    #[test]
    fn levels_beside_a_fixed_column_are_those_of_the_solution() {
        // With p moved by 1e-10 the level of x was off by 1e5.
        let Some(out) = solve(
            "variables z,x,y,p; equations o,a,b,c; y.l=121644.03991146793; y.lo=0.001;
             x.l=1833333333333333.2; x.lo=0; p.fx=3; a.. 4*x*p=e=1.66e16+3*power(y,3);
             b.. power(y,3)-4*x*p=e=-2.02e16; c.. power(y,3)=e=1.8e15; o.. z=e=0;
             model m/all/; option nlp=ipopt; solve m using nlp min z;",
        ) else {
            return;
        };
        let s = &out[0];
        assert_eq!(s["model_status"], 2, "{s}");
        let level = |name: &str| {
            let names = s["columns"].as_array().unwrap();
            let j = names.iter().position(|c| c[0] == name).unwrap();
            s["primal"][j].as_f64().unwrap()
        };
        assert_eq!(level("p"), 3.);
        assert!((level("x") / (2.2e16 / 12.) - 1.).abs() < 1e-15, "{s}");
        // The equations are listed at this point, too. The constant of a
        // belongs to its nonlinear part.
        for (level, right) in s["equation_levels"]
            .as_array()
            .unwrap()
            .iter()
            .zip([0., 0., -2.02e16, 1.8e15])
        {
            let off = level.as_f64().unwrap_or(0.) - right;
            assert!(off.abs() <= 1e-15 * 2e16, "{s}");
        }
    }

    #[test]
    fn a_fixed_factor_does_not_move_the_levels_beside_it() {
        let Some(out) = solve(
            "variables z,p,g,x,y; equations o,a,b,c; p.fx=4; g.fx=268435456;
             x.l=525860864; y.l=559480832; o.. z=e=1; a.. 3.25*x*p+y*p=e=11312037888;
             b.. -x+12*y+g=e=13170114560; c.. 3.5*x*p-2*y*p=e=-1589641216;
             model m/all/; solve m using nlp min z;",
        ) else {
            return;
        };
        let s = &out[0];
        assert_eq!(s["model_status"], 2, "{s}");
        let names = s["columns"].as_array().unwrap();
        for (name, level) in [("x", 525860864.), ("y", 1118961664.)] {
            let j = names.iter().position(|c| c[0] == name).unwrap();
            let off = s["primal"][j].as_f64().unwrap() - level;
            assert!(off.abs() < 1e-5, "{name} {off}: {s}");
        }
    }

    #[test]
    fn a_solution_is_found_if_the_equations_leave_a_column_open() {
        // The first equation follows from the others, and t can have any level.
        let Some(out) = solve(
            "variables z,x,y,p,t,q; equations a,b,c; z.fx=0; x.l=28809720.58; y.l=4.7e14;
             y.lo=0; p.l=1; t.l=5e-6; q.fx=3162277.6601683795;
             a.. 12*sqr(x)-9*y*p-4*t*q=e=5729999999999936; b.. 4*sqr(x)-y*p=e=2.85e15;
             c.. -3*y*p-2*t*q=e=-1410000000000032; model m/all/; solve m using nlp min z;",
        ) else {
            return;
        };
        assert_eq!(out[0]["model_status"], 2, "{}", out[0]);
    }

    #[test]
    fn a_solution_on_a_limit_is_found_if_the_equations_leave_a_direction() {
        // Each x has its share of the total, which only the limits set. The
        // shares add up to one exactly.
        for limit in [
            "c.. x+y=l=K; d.. x+y=g=K;",
            "c.. t=e=x+y; d.. t=l=K; t.lo=K;",
        ] {
            for option in ["", "option nlp=ipopt;"] {
                let Some(out) = solve(&format!(
                    "scalar K /765432198765.4321/; positive variables x,y,t; variable z;
                     equations o,a,b,c,d; x.l=0.5*K; y.l=0.5*K; t.l=K; o.. z=e=1;
                     a.. x=e=0.375*(x+y); b.. y=e=0.625*(x+y); {limit} model m/all/;
                     {option} solve m using nlp min z;"
                )) else {
                    return;
                };
                assert_eq!(out[0]["model_status"], 2, "{limit} {option} {}", out[0]);
            }
        }
    }

    #[test]
    fn damped_steps_that_have_not_arrived_do_not_count() {
        if !opengams_native::precise::available() {
            return;
        }
        // Where IPOPT ends, the slope of k is far from the one at its level
        // of 1.2e-12. The damped steps then stop where b misses by 58,000,
        // the full ones at the solution.
        let p = crate::nonlinear::newton::tests::problem(
            "variables k,b,pb,total; equations ek,eb,ep,et; ek.. k =e= 912870.929175*k**1.5;
             eb.. b =e= 1e9*pb**0.3; ep.. pb + b/1e9 =g= 2; et.. total =e= b + 1000*k;
             k.lo=0; b.lo=0; pb.lo=0; model test /ek.k,eb.b,ep.pb,et.total/;",
            "mcp",
        );
        let level = |name: &str| match name {
            "k" => 1.1467846335871572e-10,
            "b" => 1000099112.8373783,
            "pb" => 1.0003304143282115,
            _ => 1000099112.8373784,
        };
        let x: Vec<_> = p.cols.iter().map(|v| level(&v.name)).collect();
        let rows: Vec<_> = p.rows.iter().collect();
        let at = super::beside(&p, &rows, 1, &x, 1e-3).unwrap();
        let miss = at.residuals(&rows).unwrap();
        assert!(miss.iter().all(|r| r.abs() <= 1e-6), "{miss:?}");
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
