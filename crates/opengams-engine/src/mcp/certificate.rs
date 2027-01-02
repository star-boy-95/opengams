//! Complementarity is a property of the original rows. A small merit
//! on a scaled or folded system is never a certificate.
use super::gradient::{Slopes, settled, slopes, value_enclosure};
use crate::algebra::{Step, activity};
use crate::arithmetic::Op;
use crate::generate::{Column, Problem, Row, residual::ulp};
use std::collections::BTreeMap;

pub(super) const TOL: f64 = 1e-6;

#[derive(Default, Debug)]
pub(crate) struct Failures {
    pub count: usize,
    pub total: f64,
    pub worst: f64,
    /// The row that misses most.
    row: Option<(usize, f64)>,
    unsettled: bool,
}
impl Failures {
    fn record(&mut self, amount: f64) {
        if amount <= 0. {
            self.unsettled = true;
            return;
        }
        self.count += 1;
        self.total += amount;
        self.worst = self.worst.max(amount);
    }
    pub fn clean(&self) -> bool {
        self.count == 0 && !self.unsettled
    }
}

fn step(v: &Column) -> f64 {
    TOL.min(1e-3 * (v.up - v.lo))
}

/// A tiny slope narrows the allowed absolute residual. A large slope on
/// a different variable pinned at its bound cannot mask a violation. One
/// on a different variable between its bounds excuses a residual that is
/// small against the terms of the equation at this point, not another.
pub(crate) fn zero_tolerance(p: &Problem, r: &Row, grad: &BTreeMap<usize, f64>, x: &[f64]) -> f64 {
    tolerance(p, r, grad, x).0
}

/// The same, after settling every slope that decides it.
fn settled_tolerance(p: &Problem, r: &Row, slopes: &mut Slopes, x: &[f64]) -> f64 {
    loop {
        let (allowed, by) = tolerance(p, r, &slopes.terms, x);
        let mut deciding = by.into_iter().flatten().chain(r.pair);
        let Some(j) = deciding.find(|j| slopes.unsure.contains(j)) else {
            return allowed;
        };
        slopes.settle(r, x, j);
    }
}

/// The tolerance, and the columns whose slopes decide it.
fn tolerance(
    p: &Problem,
    r: &Row,
    grad: &BTreeMap<usize, f64>,
    x: &[f64],
) -> (f64, [Option<usize>; 2]) {
    let own = r.pair;
    if own.is_none() && r.affine.is_some() && grad.keys().all(|&j| p.cols[j].lo == p.cols[j].up) {
        return (TOL, [None; 2]);
    }
    let limit = own.map_or(TOL, |j| step(&p.cols[j]));
    let (mut inside, mut any) = ((0f64, None), (0f64, None));
    let mut change_own = 0f64;
    for (&j, &g) in grad {
        let v = &p.cols[j];
        if v.lo == v.up {
            continue;
        }
        let change = g.abs() * step(v).min(limit);
        if change > any.0 {
            any = (change, Some(j));
        }
        if own == Some(j) {
            change_own = change;
        }
        if (own == Some(j) || v.lo < x[j] && x[j] < v.up) && change > inside.0 {
            inside = (change, Some(j));
        }
    }
    let (change, by) = if inside.0 == 0. { any } else { inside };
    if change == 0. && own.is_none() && constant(p, &r.expression) {
        return (TOL, [None; 2]);
    }
    let allowed = TOL.min(change);
    if own.is_none() || allowed <= change_own {
        return (allowed, [by, None]);
    }
    // Only slopes give the size of the terms. A term that cancels, as in
    // 1e6*sqr(p)-1e6*sqr(p), is no part of the equation.
    let (mut terms, mut largest) = (r.rhs.abs(), None);
    for (&j, &g) in grad {
        if (g * x[j]).abs() > terms {
            (terms, largest) = ((g * x[j]).abs(), Some(j));
        }
    }
    (
        allowed.min(change_own.max(TOL * terms).max(1e-3 * TOL)),
        [by, largest],
    )
}

/// Whether a row has the same value for all levels of the columns, as
/// u*y+0.1 has if u is fixed at 0. No level can remove the rounding of its
/// constants, so it is judged like a linear row with fixed columns only. A
/// slope of 0 at one point, as of sqr(y) at y = 0, does not count.
pub(crate) fn constant(p: &Problem, ops: &[Step]) -> bool {
    #[derive(Clone, Copy, PartialEq)]
    enum Part {
        Zero,
        Constant,
        Moves,
    }
    use Part::{Constant, Moves, Zero};
    let number = |v: f64| if v == 0. { Zero } else { Constant };
    let mut stack: Vec<Part> = Vec::new();
    for &step in ops {
        let part = match step {
            Step::Number(v) => number(v),
            Step::Column(j) => match p.cols.get(j) {
                Some(v) if v.lo == v.up => number(v.lo),
                _ => Moves,
            },
            Step::Absent(_) => Moves,
            _ => {
                let Some(first) = stack.len().checked_sub(step.arity()) else {
                    return false;
                };
                let args = stack.split_off(first);
                if step == Step::Binary(Op::Mul) && args.contains(&Zero) {
                    Zero
                } else if args.contains(&Moves) {
                    Moves
                } else {
                    Constant
                }
            }
        };
        stack.push(part);
    }
    matches!(stack[..], [Zero | Constant])
}

fn allowance(dist: f64, near: f64, tol: f64) -> f64 {
    if dist > near {
        tol
    } else if dist > 0. {
        tol.max(TOL / dist)
    } else {
        f64::INFINITY
    }
}

/// What a residual may exceed its tolerance by, to tell a violation from
/// a point that no search can improve.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Slack {
    None,
    /// A step to the next number changes the residual by this much.
    LastDigit,
    /// Also what binary64 does not show of it.
    Unseen,
}

/// Whether the slopes are unknown, and what the row may miss by.
fn row_tolerance(
    p: &Problem,
    r: &Row,
    x: &[f64],
    slack: Slack,
    grad: Option<Slopes>,
) -> (bool, f64) {
    let unknown = grad.is_none();
    let mut grad = grad.unwrap_or_default();
    let mut tol = if unknown {
        0.
    } else {
        settled_tolerance(p, r, &mut grad, x)
    };
    if slack != Slack::None {
        tol += grad
            .terms
            .iter()
            .filter(|(j, _)| p.cols[**j].lo != p.cols[**j].up)
            .map(|(&j, &g)| g.abs() * ulp(x[j]))
            .sum::<f64>();
    }
    (unknown, tol)
}

/// The range that the row's value has to lie in.
fn window(p: &Problem, r: &Row, x: &[f64], tol: f64) -> (f64, f64) {
    let Some(j) = r.pair else {
        return (-tol, tol);
    };
    let v = &p.cols[j];
    let near = step(v);
    (
        -allowance(v.up - x[j], near, tol),
        allowance(x[j] - v.lo, near, tol),
    )
}

/// Note a column whose row holds it at a bound.
fn hold(held: &mut Option<Vec<f64>>, x: &[f64], j: usize, bound: f64) {
    if x[j] != bound {
        held.get_or_insert_with(|| x.to_vec())[j] = bound;
    }
}

#[cfg(test)]
thread_local! {
    /// Lets a test compare with the verdicts of MPFR alone.
    static EXACT: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
}

/// True if the outward binary64 range alone shows that the exact range,
/// which lies inside it, passes, and which bound it holds the column at.
/// Any doubt, and every failing row, is left to MPFR. Not for
/// `Slack::Unseen`, whose tolerance depends on the exact range.
fn plainly_passes(
    p: &Problem,
    r: &Row,
    x: &[f64],
    slack: Slack,
    held: &mut Option<Vec<f64>>,
) -> bool {
    #[cfg(test)]
    if EXACT.get() {
        return false;
    }
    let Some([lo, hi]) = value_enclosure(&r.expression, x) else {
        return false;
    };
    // The exact range must ask for slopes if and only if this one does.
    let inside = -TOL <= lo && hi <= TOL;
    if slack == Slack::None && !inside && lo <= TOL && hi >= -TOL {
        return false;
    }
    let grad = if slack != Slack::None || inside {
        // Slopes that need MPFR cost more than the exact range saves.
        let Some(grad) = settled(r, x) else {
            return false;
        };
        grad
    } else {
        Slopes::default()
    };
    let (_, tol) = row_tolerance(p, r, x, slack, Some(grad));
    let (low, high) = window(p, r, x, tol);
    if !(low <= lo && hi <= high) {
        return false;
    }
    let Some(j) = r.pair else { return true };
    if lo > tol {
        hold(held, x, j, p.cols[j].lo);
    } else if hi < -tol {
        hold(held, x, j, p.cols[j].up);
    } else {
        return -tol <= lo && hi <= tol;
    }
    true
}

fn check(p: &Problem, x: &[f64], slack: Slack, first: bool) -> Option<Failures> {
    if x.len() != p.cols.len() || !x.iter().all(|v| v.is_finite()) {
        return None;
    }
    let mut failures = Failures::default();
    for (col, &v) in p.cols.iter().zip(x) {
        let outside = (col.lo - v).max(v - col.up);
        if outside > 0. {
            failures.record(outside);
            if first {
                return Some(failures);
            }
        }
    }
    let mut held = None;
    for (i, r) in p.rows.iter().enumerate() {
        if r.pair.is_some_and(|j| p.cols[j].lo == p.cols[j].up) {
            continue;
        }
        if slack != Slack::Unseen && plainly_passes(p, r, x, slack, &mut held) {
            continue;
        }
        let [lo, hi] = r.interval(x)?;
        if lo == 0. && hi == 0. {
            continue;
        }
        // Away from zero only the bound sign can settle the row. Avoid
        // differentiating there during the search.
        let need = slack != Slack::None || lo <= TOL && hi >= -TOL;
        let grad = if need {
            slopes(r, x)
        } else {
            Some(Slopes::default())
        };
        let (unknown, mut tol) = row_tolerance(p, r, x, slack, grad);
        if slack == Slack::Unseen {
            tol += r.hidden(x, [lo, hi]);
        }
        let (low, high) = window(p, r, x, tol);
        if low <= lo && hi <= high {
            if let Some(j) = r.pair
                && (hi > tol || lo < -tol)
            {
                let v = &p.cols[j];
                hold(&mut held, x, j, if hi > tol { v.lo } else { v.up });
            }
        } else {
            let gap = if unknown || hi >= low && lo <= high {
                0.
            } else if let Some(j) = r.pair {
                let v = &p.cols[j];
                lo.max(-hi)
                    .min(if lo > 0. { x[j] - v.lo } else { v.up - x[j] })
            } else {
                lo.max(-hi)
            };
            if gap > failures.row.map_or(0., |(_, worst)| worst) {
                failures.row = Some((i, gap));
            }
            failures.record(gap);
            if first {
                return Some(failures);
            }
        }
    }
    // A row like p**(-0.5) near zero must not certify p at zero.
    // Until a finite limiting value can be proved, decline these points.
    if let Some(at_bounds) = held {
        for r in &p.rows {
            if !r.pair.is_some_and(|j| p.cols[j].lo == p.cols[j].up) {
                // Only whether the row has a value there matters.
                if value_enclosure(&r.expression, &at_bounds).is_none() {
                    r.interval(&at_bounds)?;
                }
            }
        }
    }
    Some(failures)
}

pub(crate) fn failures(p: &Problem, x: &[f64]) -> Option<Failures> {
    check(p, x, Slack::None, false)
}
/// The row that a point misses most, and by how much, if that is more than
/// the feasibility tolerance and what floats leave open.
pub(crate) fn worst(p: &Problem, x: &[f64]) -> Option<(usize, f64)> {
    let row = match check(p, x, Slack::Unseen, false) {
        Some(failures) => failures.row,
        // Some row as written has no value: judge what the solver saw.
        None => p
            .rows
            .iter()
            .enumerate()
            .filter_map(|(i, r)| Some((i, gap(p, r, x)?)))
            .reduce(|a, b| if b.1 > a.1 { b } else { a }),
    };
    row.filter(|&(_, off)| off > TOL)
}
/// How far floats see a row from being complementary, infinite if undefined.
fn gap(p: &Problem, r: &Row, x: &[f64]) -> Option<f64> {
    let own = r.pair.map(|j| (&p.cols[j], x[j]));
    if own.is_some_and(|(v, _)| v.lo == v.up) {
        return None;
    }
    let Some(value) = r.residual(x).ok().filter(|v| v.is_finite()) else {
        return Some(f64::INFINITY);
    };
    let room = own.map(|(v, a)| if value > 0. { a - v.lo } else { v.up - a });
    Some(value.abs().min(room.unwrap_or(f64::INFINITY)))
}
pub fn solved(p: &Problem, x: &[f64]) -> bool {
    check(p, x, Slack::None, true).is_some_and(|f| f.clean())
}
fn open(p: &Problem, x: &[f64], slack: Slack) -> bool {
    failures(p, x).is_some_and(|v| {
        !v.clean() && (v.worst == 0. || check(p, x, slack, true).is_some_and(|f| f.clean()))
    })
}
/// Whether the search ends here without a verdict.
pub fn undecided(p: &Problem, x: &[f64]) -> bool {
    open(p, x, Slack::LastDigit)
}
/// Whether the point where it ended proves nothing.
pub fn unproven(p: &Problem, x: &[f64]) -> bool {
    open(p, x, Slack::Unseen) || p.rows.iter().any(|r| undefined(r, x))
}
/// Whether no equation misses by more than the feasibility tolerance. Such
/// a point is no evidence that the model has no solution.
pub fn within_tolerance(p: &Problem, x: &[f64]) -> bool {
    failures(p, x).is_some_and(|f| f.worst <= TOL)
}
/// Whether only the row as written has no value: because of a column that is
/// not in the model, or in a term whose coefficient rounded to 0.
fn undefined(r: &Row, x: &[f64]) -> bool {
    let absent = r.expression.iter().any(|op| matches!(op, Step::Absent(_)));
    let valued = |ops| activity::value(ops, x, r.line).is_ok();
    let lost = || !valued(&r.expression) && (r.affine.is_some() || valued(&r.folded));
    (absent || lost()) && r.interval(x).is_none()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::algebra::Step::{Binary, Column as Variable, Number};
    use crate::arithmetic::Op;
    #[test]
    fn exact_bound_signs_and_small_slopes() {
        if !opengams_native::precise::available() {
            return;
        }
        let expr = vec![Variable(0), Number(1e-12), Binary(Op::Mul)];
        let mut p = Problem {
            cols: vec![Column {
                name: "x".into(),
                key: vec![],
                lo: 0.,
                up: 1.,
                initial: 0.,
                integer: false,
            }],
            rows: vec![Row {
                name: "e".into(),
                key: vec![],
                sense: "e",
                expression: expr.clone(),
                folded: expr,
                level_shift: 0.,
                affine: None,
                rhs: 0.,
                line: 1,
                pair: Some(0),
            }],
            ..Default::default()
        };
        assert!(solved(&p, &[0.]));
        assert!(!solved(&p, &[0.1]));
        assert!(!solved(&p, &[-1e-15]));
        p.rows[0].expression = vec![
            Number(1e16),
            Number(1.),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
        ];
        assert!(!solved(&p, &[1.]));
        assert!(solved(&p, &[0.]));
        p.rows[0].expression = vec![Variable(0), Number(-0.5), Binary(Op::Pow)];
        assert!(!solved(&p, &[1e-14]));
    }

    #[test]
    fn only_a_row_that_no_level_changes_is_judged_as_a_constant() {
        if !opengams_native::precise::available() {
            return;
        }
        for (row, status) in [
            ("u*y+0.1+0.2=e=0.3+0*x", 16),
            ("exp(u)*0.1+y*u*sqr(x)+0.2=e=0.3", 16),
            // The tolerance is that of a linear row without variables.
            ("u*y+0.1+0.2=e=0.3-9e-7", 16),
            ("u*y+0.1+0.2=e=0.3-1e-5", 5),
            // At the start of y all slopes are 0, also that of u.
            ("u*(y-0.4)+0.1+0.2=e=0.3-9e-7", 16),
            // Here y could change the row, so a slope of 0 excuses nothing.
            ("1e-8*sqr(y)=e=-1e-9", 0),
            ("(u+1e-9)*sqr(y)=e=-1e-10", 0),
        ] {
            let out = crate::run(&crate::Job {
                source: format!(
                    "variables x,y,u; equations e,f; x.l=1.3; y.l=0.4; u.fx=0; e..{row};
                     f..sqr(y-1)*0+x=e=2; model m/e,f/; option cns=mcp; solve m using cns;"
                ),
                ..Default::default()
            });
            let found = out["solves"][0]["model_status"].as_u64().unwrap();
            assert!(found == status || status == 0 && found != 16, "{row} {out}");
        }
    }

    #[test]
    fn cancelled_slopes_do_not_certify_the_start() {
        if !opengams_native::precise::available() {
            return;
        }
        for term in [
            "1e-8*(p-1)+(1e16+1-1e16-1)*p",
            "(1e16+1-1e16-1+1e-8)*p-1e-8",
            "1e-8*(p-1)+(sum(i,c(i))-1)*p",
            "1e-8*(p-1)+(a*a+1-a*a-1)*sqr(p)",
            "1e-8*(p-1)+(1e16+1-1e16-1)",
            "1e-7*1e7*p-1",
        ] {
            for (kind, rows, status) in [("mcp", "e.p", 1), ("cns", "e", 16)] {
                let out = crate::run(&crate::Job {
                    source: format!(
                        "set i /1*3/; parameter c(i) /1 1e16, 2 1, 3 -1e16/;
                         scalar a /1e8/; positive variable p; equation e; p.l=0.5; p.up=2;
                         e.. {term}=e=0; model m /{rows}/; option {kind}=mcp; solve m using {kind};"
                    ),
                    ..Default::default()
                });
                let result = &out["solves"][0];
                assert_eq!(result["model_status"], status, "{term} {out}");
                assert!(
                    (result["primal"][0].as_f64().unwrap() - 1.).abs() <= 1e-6,
                    "{term} {out}"
                );
            }
        }
    }

    #[test]
    fn a_cancelled_term_neither_excuses_a_residual_nor_proves_infeasibility() {
        if !opengams_native::precise::available() {
            return;
        }
        let run = |rows: &str| {
            let out = crate::run(&crate::Job {
                source: format!(
                    "positive variables p, y; equations e1, e2; p.l=0.5; p.up=8; y.l=0.001;
                     e1.. {rows}=e=0; e2.. y=e=0.001;
                     model m/e1.p,e2.y/; option mcp=mcp; solve m using mcp;"
                ),
                ..Default::default()
            });
            let s = &out["solves"][0];
            (
                s["model_status"].as_u64().unwrap(),
                s["primal"][0].as_f64().unwrap(),
            )
        };
        for term in [
            "(1e16+1-1e16-1)*sqr(p)",
            "1e6*sqr(p)-1e6*sqr(p)",
            "1e6*exp(p)-1e6*exp(p)",
        ] {
            let (status, p) = run(&format!("1e-8*(p-1)+(y-0.001)+{term}"));
            assert!(
                status == 7 || status == 1 && (p - 1.).abs() < 0.2,
                "{term} {status} {p}"
            );
        }
        // The root p = 1 exists, but binary64 does not see the way to it.
        for row in [
            "1e-8*(p-1)+(1e4+1e-13-1e4-1e-13)*sqr(p)",
            "1e-10*((1e16+1-1e16)*p-1)+(1e4+1e-13-1e4-1e-13)*sqr(p)",
        ] {
            let (status, p) = run(row);
            assert!(
                status == 7 || status == 1 && (p - 1.).abs() < 1e-5,
                "{row} {status} {p}"
            );
        }
    }

    #[test]
    fn a_slope_that_does_not_exist_leaves_the_others_their_tolerance() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        // The price y of a factor in excess supply is 0.
        for term in ["sqrt(y)", "y**0.5", "entropy(y)", "y**0.3*w**0.7"] {
            for solver in ["mcp", "ipopt"] {
                let out = crate::run(&crate::Job {
                    source: format!(
                        "positive variables p, y, w; equations e1, e2; p.lo=0.01; p.up=9;
                         p.l=1; w.fx=2; e1.. p*p+p*{term}=e=3.3; e2.. y=g=p-7;
                         model m/e1.p,e2.y/; option mcp={solver}; solve m using mcp;"
                    ),
                    ..Default::default()
                });
                let s = &out["solves"][0];
                assert_eq!(s["model_status"], 1, "{term} {solver} {s}");
                let p = s["primal"][0].as_f64().unwrap();
                assert!((p - 3.3f64.sqrt()).abs() < 1e-4, "{term} {solver} {p}");
            }
        }
    }

    #[test]
    fn a_large_slope_on_another_variable_excuses_only_small_residuals() {
        if !opengams_native::precise::available() {
            return;
        }
        // With y=0 the second row is negative for every x in [0,1].
        for (shift, at_zero) in [("5e-7", false), ("0", true)] {
            let out = crate::run(&crate::Job {
                source: format!(
                    "variable y; positive variable x; x.up=1; equations a,b;
                     a.. y=e=0; b.. 1e6*y+1e-8*x-{shift}=e=0;
                     model m/a.y,b.x/; solve m using mcp;"
                ),
                ..Default::default()
            });
            let result = &out["solves"][0];
            assert_eq!(result["model_status"], 1, "{out}");
            assert_eq!(result["primal"][1] == 0., at_zero, "{out}");
        }
    }

    /// The same verdict in every part, with and without binary64. Returns how
    /// many rows binary64 alone passed.
    fn compare(p: &Problem, x: &[f64], label: &str) -> usize {
        for slack in [Slack::None, Slack::LastDigit, Slack::Unseen] {
            for first in [false, true] {
                let run = |exact| {
                    EXACT.set(exact);
                    let found = check(p, x, slack, first);
                    EXACT.set(false);
                    format!("{found:?}")
                };
                assert_eq!(run(false), run(true), "{label} {slack:?} first {first}");
            }
        }
        let passed = |r: &&Row| plainly_passes(p, r, x, Slack::None, &mut None);
        p.rows.iter().filter(passed).count()
    }

    fn number(v: f64) -> Vec<Step> {
        vec![Number(v)]
    }
    fn column(j: usize) -> Vec<Step> {
        vec![Variable(j)]
    }
    fn binary(a: Vec<Step>, b: Vec<Step>, op: Op) -> Vec<Step> {
        a.into_iter().chain(b).chain([Binary(op)]).collect()
    }
    fn unary(a: Vec<Step>, op: &'static str) -> Vec<Step> {
        a.into_iter().chain([Step::Function(op)]).collect()
    }
    fn extremum(a: Vec<Step>, b: Vec<Step>, minimum: bool) -> Vec<Step> {
        a.into_iter()
            .chain(b)
            .chain([Step::Extremum(minimum)])
            .collect()
    }
    fn add(a: Vec<Step>, b: Vec<Step>) -> Vec<Step> {
        binary(a, b, Op::Add)
    }
    fn sub(a: Vec<Step>, b: Vec<Step>) -> Vec<Step> {
        binary(a, b, Op::Sub)
    }
    fn mul(a: Vec<Step>, b: Vec<Step>) -> Vec<Step> {
        binary(a, b, Op::Mul)
    }

    fn row(expression: Vec<Step>, pair: Option<usize>) -> Row {
        Row {
            name: "e".into(),
            key: vec![],
            sense: "e",
            folded: expression.clone(),
            expression,
            level_shift: 0.,
            affine: None,
            rhs: 0.,
            line: 1,
            pair,
        }
    }

    fn variable(lo: f64, up: f64) -> Column {
        Column {
            name: "x".into(),
            key: vec![],
            lo,
            up,
            initial: lo.max(-1.).min(up.min(1.)),
            integer: false,
        }
    }

    #[test]
    fn a_row_whose_slopes_need_mpfr_is_left_to_its_exact_value() {
        if !opengams_native::precise::available() {
            return;
        }
        // All are exactly 0, which MPFR shows without any slope.
        let one = || number(1.);
        for (expression, at, fast) in [
            (sub(extremum(column(0), one(), false), one()), 1., false),
            (unary(sub(column(0), one()), "abs"), 1., false),
            (
                sub(extremum(column(0), one(), false), number(1.5)),
                1.5,
                true,
            ),
            (sub(column(0), one()), 1., true),
        ] {
            let p = Problem {
                cols: vec![variable(0., 2.)],
                rows: vec![row(expression, Some(0))],
                ..Default::default()
            };
            assert_eq!(
                compare(&p, &[at], "tie") == 1,
                fast,
                "{:?}",
                p.rows[0].expression
            );
        }
    }

    #[test]
    fn fast_rows_keep_the_exact_verdict_at_adversarial_points() {
        if !opengams_native::precise::available() {
            return;
        }
        let x = Variable(0);
        let large = add(number(1e16), number(1.));
        let cancelled = sub(sub(large, number(1e16)), number(1.));
        let rows = [
            add(
                mul(number(1e-8), sub(column(0), number(1.))),
                mul(cancelled, column(0)),
            ),
            add(
                sub(
                    mul(number(1e6), unary(column(0), "exp")),
                    mul(number(1e6), unary(column(0), "exp")),
                ),
                mul(number(1e-8), sub(column(0), number(1.))),
            ),
            number(TOL.next_down()),
            number(TOL.next_up()),
            number((-TOL).next_down()),
            number((-TOL).next_up()),
            binary(column(0), number(-0.5), Op::Pow),
            unary(add(column(0), number(1e-300)), "log"),
            unary(column(0), "sqrt"),
            binary(column(0), add(column(0), number(1e-300)), Op::Div),
            extremum(column(0), number(1e-7), true),
            extremum(column(0), number(-1e-7), false),
            vec![x, Number(1e-12), Binary(Op::Mul)],
        ];
        for (lo, up) in [
            (0., 2.),
            (0., f64::INFINITY),
            (f64::NEG_INFINITY, f64::INFINITY),
        ] {
            for pair in [None, Some(0)] {
                for expression in &rows {
                    let p = Problem {
                        cols: vec![variable(lo, up)],
                        rows: vec![row(expression.clone(), pair)],
                        ..Default::default()
                    };
                    for at in [1e-14, 1e-12, 1e-8, 1e-6, 1., 1.5] {
                        compare(&p, &[at], "adversarial");
                    }
                }
            }
        }
        let fixed = Problem {
            cols: vec![variable(1., 1.)],
            rows: vec![row(rows[0].clone(), Some(0))],
            ..Default::default()
        };
        compare(&fixed, &[1.], "fixed pair");
        // Ranges that straddle the tolerance, and a second row that has no
        // value if the first one holds x at 0.
        let wide = sub(add(column(0), number(1e9)), number(1e9));
        let log = unary(column(0), "log");
        for k in -40..40 {
            let p = Problem {
                cols: vec![variable(0., 2.)],
                rows: vec![
                    row(
                        add(wide.clone(), number(TOL + 1e-8 * f64::from(k))),
                        Some(0),
                    ),
                    row(sub(log.clone(), log.clone()), None),
                ],
                ..Default::default()
            };
            compare(&p, &[1e-8], "held");
        }
    }

    struct Draw(u64);
    impl Draw {
        fn next(&mut self) -> u64 {
            self.0 = self
                .0
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            self.0 >> 11
        }
        fn uniform(&mut self) -> f64 {
            self.next() as f64 / (1u64 << 53) as f64
        }
        fn pick(&mut self, n: usize) -> usize {
            (self.next() % n as u64) as usize
        }
        fn constant(&mut self) -> f64 {
            let sign = if self.pick(2) == 0 { -1. } else { 1. };
            match self.pick(8) {
                0 => 0.,
                1 => sign * 10f64.powf(16. * self.uniform() - 8.),
                2 => sign * 1e16,
                3 => sign * 1e-16,
                _ => sign * 4. * self.uniform(),
            }
        }
    }

    fn positive_part(expression: Vec<Step>) -> Vec<Step> {
        add(unary(expression, "abs"), number(0.05))
    }

    fn random_expression(draw: &mut Draw, depth: usize) -> Vec<Step> {
        if depth == 0 || draw.uniform() < 0.35 {
            return if draw.uniform() < 0.55 {
                column(draw.pick(3))
            } else {
                number(draw.constant())
            };
        }
        let a = random_expression(draw, depth - 1);
        match draw.pick(10) {
            0 => add(a, random_expression(draw, depth - 1)),
            1 => sub(a, random_expression(draw, depth - 1)),
            2 => mul(a, random_expression(draw, depth - 1)),
            3 => binary(
                a,
                positive_part(random_expression(draw, depth - 1)),
                Op::Div,
            ),
            4 => binary(
                positive_part(a),
                number([0.25, 0.5, -0.5, 2.][draw.pick(4)]),
                Op::Pow,
            ),
            5 => unary(mul(number(0.1), a), "exp"),
            6 => unary(positive_part(a), "log"),
            7 => unary(positive_part(a), "sqrt"),
            8 => unary(a, "sqr"),
            _ => extremum(a, random_expression(draw, depth - 1), draw.pick(2) == 0),
        }
    }

    #[test]
    fn fast_rows_keep_the_exact_verdict_on_random_rows() {
        if !opengams_native::precise::available() {
            return;
        }
        let (mut passed, mut rows_seen) = (0, 0);
        for seed in 0..600u64 {
            let mut draw = Draw(0x9e3779b97f4a7c15 ^ seed.wrapping_mul(0xbf58476d1ce4e5b9));
            let bounds = match seed % 4 {
                0 => [(0., 4.), (0., 4.), (0., 4.)],
                1 => [(0., f64::INFINITY), (0., 4.), (-4., 4.)],
                2 => [(f64::NEG_INFINITY, f64::INFINITY), (0., 4.), (0., 4.)],
                _ => [(1., 1.), (0., f64::INFINITY), (-4., 4.)],
            };
            let cols: Vec<_> = bounds.iter().map(|&(lo, up)| variable(lo, up)).collect();
            let x: Vec<f64> = cols
                .iter()
                .map(|v| {
                    let at = match draw.pick(4) {
                        0 => v.lo,
                        1 => v.lo + 1e-9,
                        _ => 2. * draw.uniform(),
                    };
                    if at.is_finite() {
                        at.max(v.lo).min(v.up)
                    } else {
                        0.
                    }
                })
                .collect();
            let rows: Vec<_> = (0..1 + draw.pick(3))
                .map(|_| {
                    let mut e = random_expression(&mut draw, 3);
                    let pair = (draw.pick(5) > 0).then(|| draw.pick(3));
                    // Put most rows at, or around, the edge of the tolerance.
                    let mut r = row(e.clone(), pair);
                    if let Ok(value) = r.residual(&x)
                        && value.is_finite()
                        && draw.pick(5) > 0
                    {
                        let off = [0., TOL, TOL * (1. + 1e-9), TOL * (1. - 1e-9), 1e-9, 0.1];
                        let sign = [1., -1.][draw.pick(2)];
                        e = sub(e, number(value + sign * off[draw.pick(6)]));
                        r = row(e, pair);
                    }
                    r
                })
                .collect();
            rows_seen += rows.len();
            let p = Problem {
                cols,
                rows,
                ..Default::default()
            };
            passed += compare(&p, &x, &format!("seed {seed}"));
        }
        // Both paths have to be in use.
        assert!(
            passed > rows_seen / 10 && passed < rows_seen,
            "{passed}/{rows_seen}"
        );
    }
}
