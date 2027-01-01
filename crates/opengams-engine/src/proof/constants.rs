//! Decide constant equations while the original column bounds are still
//! available. A zero *collected* coefficient need not be zero as written.
//! Repeated uses of the same column have the same value throughout.
use super::{Exact, Step, interval_of};
use crate::arithmetic::Op;
use crate::error::{Diagnostic, Result};
use crate::generate::{Column, Problem, Row};
use crate::results::Solution;
use num_traits::{Signed, ToPrimitive, Zero};

/// Doubts about a generated model that its rows do not show.
#[derive(Clone, Default, Debug)]
pub struct Open {
    /// Rows that were left out without knowing if they hold.
    pub undecided: Vec<String>,
    /// One of them that is off as computed, and by how much.
    pub missed: Option<(String, f64)>,
    /// The first equation with a condition or value that nobody can trust.
    pub doubtful: Option<String>,
}

#[derive(Clone, Default)]
pub(crate) struct Decisions {
    /// The first row that no point can satisfy, and by how much.
    infeasible: Option<String>,
    /// Rows that could not be decided. They can only remove points.
    uncertain: Vec<String>,
    /// One of them that is off as computed, and by how much. It has left
    /// the model, so nothing at the solution can show that.
    missed: Option<(String, f64)>,
    /// The last row that does not hold, if an uncertain condition decided
    /// whether it is there and what it says.
    broken: Option<String>,
    /// A coefficient or constant is a convention such as INF - INF = 0.
    /// No statement about the model can then be proved.
    undefined: bool,
    /// The sign of a written condition is unknown, so rows or terms may
    /// be missing from the generated model or wrongly included in it.
    condition: bool,
    /// The first equation that made one of these two true.
    doubtful: Option<String>,
    free: Vec<(usize, &'static str)>,
}

enum Verdict {
    Holds([f64; 2]),
    Violated(f64),
    Unknown,
}

fn holds(sense: &str, interval: Option<[f64; 2]>) -> Verdict {
    let Some([lo, hi]) = interval else {
        return Verdict::Unknown;
    };
    let min = if sense == "l" {
        f64::NEG_INFINITY
    } else {
        -1e-6
    };
    let max = if sense == "g" { f64::INFINITY } else { 1e-6 };
    if lo >= min && hi <= max {
        Verdict::Holds([lo, hi])
    } else if hi < min || lo > max {
        Verdict::Violated(lo.max(-hi))
    } else {
        Verdict::Unknown
    }
}

fn bounds(ops: &[Step], cols: &[Column]) -> Option<[f64; 2]> {
    let mut point = true;
    let mut leaves = Vec::with_capacity(ops.len());
    for &s in ops {
        leaves.push(match s {
            Step::Column(j) if cols.get(j)?.lo == cols[j].up => Step::Number(cols[j].lo),
            Step::Column(_) | Step::Absent(_) => {
                point = false;
                s
            }
            _ => s,
        });
    }
    if !point {
        // Simplify a difference only inside its own additive subtree.
        // For example sqrt(x-x) is identically zero but sqrt(x)-sqrt(x)
        // is not defined throughout an unrestricted x domain.
        let mut simplified = leaves.clone();
        for step in &mut simplified {
            if let Step::Column(j) = *step {
                *step = Step::Absent(usize::MAX - j);
            }
        }
        super::remove_additive_cancellations(&mut simplified);
        if !simplified.iter().any(|op| matches!(op, Step::Absent(_))) {
            leaves = simplified;
            point = true;
        }
    }
    #[cfg(feature = "native")]
    if point {
        // The reference uses two directed decimal precisions. Retain its
        // uncertainty even if a rational simplification would erase it.
        if let Some(interval) = crate::decimal::interval(&leaves, &[]) {
            return Some(interval);
        }
        if let Some(interval) = crate::tape::enclosure::original(&leaves, &[]) {
            return Some(interval);
        }
    }
    #[cfg(not(feature = "native"))]
    let _ = point;
    interval_of(&Exact::rebuild(&leaves)?, |j| {
        let c = cols.get(j)?;
        Some([c.lo, c.up])
    })
}

/// The provable sign of an operand without variables, 1 or -1.
pub(crate) fn sign(ops: &[Step]) -> Option<f64> {
    match bounds(ops, &[])? {
        [lo, _] if lo > 0. => Some(1.),
        [_, hi] if hi < 0. => Some(-1.),
        _ => None,
    }
}

/// Remove data infinities from a comparison `a - b` before the finite
/// checks. An infinity as written absorbs any finite operand, however it
/// was rounded. Return None where the result is undefined or depends on
/// the sign of an operand that cannot be settled.
fn extended_difference(ops: &[Step]) -> Option<[f64; 2]> {
    enum Part {
        // The operations of a finite operand start here in the output.
        Finite(usize),
        Infinite(f64),
    }
    use Part::{Finite, Infinite};
    let (&Step::Binary(Op::Sub), ops) = ops.split_last()? else {
        return None;
    };
    let mut out: Vec<Step> = Vec::with_capacity(ops.len());
    let mut stack: Vec<Part> = Vec::new();
    for &step in ops {
        if let Step::Number(v) = step {
            if v.is_nan() {
                return None;
            }
            stack.push(if v.is_infinite() {
                Infinite(v)
            } else {
                out.push(step);
                Finite(out.len() - 1)
            });
            continue;
        }
        let args = stack.split_off(stack.len().checked_sub(step.arity())?);
        if let Some(start) = args.iter().try_fold(out.len(), |first, a| match a {
            Finite(i) => Some(first.min(*i)),
            Infinite(_) => None,
        }) {
            out.push(step);
            stack.push(Finite(start));
            continue;
        }
        let part = match (step, args.as_slice()) {
            (Step::Neg, [Infinite(a)]) => Infinite(-a),
            (Step::Function("abs" | "sqr"), [Infinite(_)]) => Infinite(f64::INFINITY),
            (Step::Binary(op), [a, b]) => {
                // The finite operand must have a value as written.
                let mut finite = |i: usize| {
                    let ends = bounds(&out[i..], &[])?;
                    out.truncate(i);
                    ends.iter().all(|v| v.is_finite()).then_some(ends)
                };
                match (op, a, b) {
                    (Op::Add, Infinite(a), Infinite(b)) if a == b => Infinite(*a),
                    (Op::Sub, Infinite(a), Infinite(b)) if a != b => Infinite(*a),
                    (Op::Mul, Infinite(a), Infinite(b)) => Infinite(a * b),
                    (Op::Add | Op::Sub, Infinite(v), &Finite(i)) => {
                        finite(i)?;
                        Infinite(*v)
                    }
                    (Op::Add | Op::Sub, &Finite(i), Infinite(v)) => {
                        finite(i)?;
                        Infinite(if op == Op::Add { *v } else { -v })
                    }
                    (Op::Mul | Op::Div, Infinite(v), &Finite(i))
                    | (Op::Mul, &Finite(i), Infinite(v)) => {
                        let [lo, hi] = finite(i)?;
                        if lo <= 0. && hi >= 0. {
                            return None;
                        }
                        Infinite(v * lo.signum())
                    }
                    (Op::Div, &Finite(i), Infinite(_)) => {
                        finite(i)?;
                        out.push(Step::Number(0.));
                        Finite(i)
                    }
                    _ => return None,
                }
            }
            _ => return None,
        };
        stack.push(part);
    }
    match stack.as_slice() {
        [Infinite(a), Infinite(b)] if a == b => Some([0.; 2]),
        [Infinite(a), Infinite(_)] => Some([*a; 2]),
        [Infinite(a), Finite(i)] => bounds(&out[*i..], &[]).map(|_| [*a; 2]),
        [Finite(i), Infinite(b)] => bounds(&out[*i..], &[]).map(|_| [-b; 2]),
        [Finite(_), Finite(_)] => {
            out.push(Step::Binary(Op::Sub));
            bounds(&out, &[])
        }
        _ => None,
    }
}

/// Rounding the decimals of a program can unbalance a constant row that
/// holds exactly as written. Decide it for the decimals, without a
/// tolerance. A column that is not fixed must cancel completely.
fn holds_as_written(sense: &str, ops: &[Step], cols: &[Column]) -> bool {
    let value = Exact::with_numbers(ops, super::decimal).and_then(|form| {
        form.value(|j| {
            let c = cols.get(j)?;
            (c.lo == c.up).then(|| super::decimal(c.lo)).flatten()
        })
    });
    value.is_some_and(|v| !super::violates(sense, &v, &super::Q::zero()))
}

/// Only fixed columns are left in the collected row.
pub(crate) fn only_fixed(p: &Problem, row: &Row) -> bool {
    let fixed = |j: usize| p.cols[j].lo == p.cols[j].up;
    if let Some(a) = &row.affine {
        a.terms.keys().all(|&j| fixed(j))
    } else {
        row.folded.iter().all(|step| match *step {
            Step::Column(j) => fixed(j),
            Step::Absent(_) => false,
            _ => true,
        })
    }
}

/// IPOPT counts an equation without a free column against the degrees
/// of freedom. Leave out those that hold as written for every value
/// within the bounds. The result has no such row and none is lost
/// silently: a free row still has its level and needs a value.
#[cfg(feature = "native")]
pub(crate) fn without_constant_rows(p: &Problem) -> Option<Problem> {
    let mut rest = p.clone();
    let mut changed = false;
    for (row, new) in p.rows.iter().zip(&mut rest.rows) {
        if row.sense == "e"
            && row.pair.is_none()
            && only_fixed(p, row)
            && matches!(
                holds(row.sense, bounds(&row.expression, &p.cols)),
                Verdict::Holds(_)
            )
        {
            new.sense = "n";
            changed = true;
        }
    }
    changed.then_some(rest)
}

fn gap_text(gap: f64) -> String {
    let sci = format!("{gap:.5e}");
    let Some((m, e)) = sci.split_once('e') else {
        return sci;
    };
    let e = e.parse::<i32>().unwrap_or_default();
    if !(-4..6).contains(&e) {
        return format!("{}e{e:+03}", m.trim_end_matches('0').trim_end_matches('.'));
    }
    let raw = format!("{gap:.prec$}", prec = (5 - e) as usize);
    if raw.contains('.') {
        raw.trim_end_matches('0').trim_end_matches('.').into()
    } else {
        raw
    }
}

/// Whether a side of a comparison is ordinary arithmetic on data, such as
/// a sum of shares. Its floats decide then, as in GAMS. It is not when its
/// terms cancel, when one is lost beside a much larger one, or when it has
/// anything but + - * /.
pub(crate) fn ordinary(ops: &[Step]) -> bool {
    // Each value with a bound on its error.
    let mut stack: Vec<(f64, f64)> = Vec::new();
    for &step in ops {
        let op = match step {
            Step::Number(x) => {
                stack.push((x, 0.));
                continue;
            }
            Step::Binary(op) => op,
            _ => return false,
        };
        let (Some((b, other)), Some((a, error))) = (stack.pop(), stack.pop()) else {
            return false;
        };
        let (value, error) = match op {
            Op::Add | Op::Sub => {
                let value = if op == Op::Add { a + b } else { a - b };
                let least = a.abs().min(b.abs());
                if least != 0. && 2.3e-16 * value.abs() > 1e-6 * least {
                    return false;
                }
                (value, error + other)
            }
            Op::Mul => (a * b, a.abs() * other + (b.abs() + other) * error),
            Op::Div if b.abs() > 2. * other => {
                let value = a / b;
                (value, 2. * (error + value.abs() * other) / b.abs())
            }
            _ => return false,
        };
        stack.push((value, 1.01 * error + 2.3e-16 * value.abs() + 1e-300));
    }
    matches!(stack[..], [(value, error)]
        if value.is_finite() && error <= 1e-12 * value.abs() + 1e-290)
}

/// Whether the difference in the original comparison has the sign that
/// was found. An interval containing zero cannot decide a branch unless
/// it is a singleton.
pub(crate) fn settles(ops: &[Step], op: Op, found: bool) -> bool {
    // An omitted record is zero, where the sine and others are exact. Their
    // enclosure allows for an error of the library even there.
    let mut exact: Vec<Step> = Vec::with_capacity(ops.len());
    for &step in ops {
        if let Step::Function(name) = step
            && let Some(Step::Number(x)) = exact.last_mut()
            && let Some(value) = super::rational(*x)
                .and_then(|q| super::special_value(name, &q))
                .and_then(|v| Some((v.to_f64()?, v)))
                .filter(|(f, v)| super::rational(*f).as_ref() == Some(v))
        {
            *x = value.0;
        } else {
            exact.push(step);
        }
    }
    let ops = &exact[..];
    let agrees = |sign| {
        crate::arithmetic::binary(op, sign, 0., 0)
            .is_ok_and(|v| crate::arithmetic::truth(v) == found)
    };
    let difference = if ops
        .iter()
        .any(|s| matches!(s, Step::Number(v) if v.is_infinite()))
    {
        extended_difference(ops)
    } else {
        bounds(ops, &[])
    };
    if difference.is_some_and(|[lo, hi]| (lo > 0. || hi < 0. || lo == hi) && agrees(lo)) {
        return true;
    }
    // The program compares decimals. If they agree with the branch
    // taken, their rounding to binary does not matter.
    Exact::with_numbers(ops, super::decimal)
        .filter(Exact::constant)
        .and_then(|form| form.offset.signum().to_f64())
        .is_some_and(agrees)
}

fn violated(name: &str, gap: f64) -> String {
    format!(
        "Equation {name} has only fixed variables or terms that cancel and is infeasible by {}",
        gap_text(gap)
    )
}

impl Decisions {
    pub(crate) fn is_clean(&self) -> bool {
        self.infeasible.is_none()
            && self.uncertain.is_empty()
            && self.missed.is_none()
            && self.broken.is_none()
            && !self.undefined
            && !self.condition
            && self.doubtful.is_none()
            && self.free.is_empty()
    }

    pub(crate) fn uncertain_condition(&mut self) {
        self.condition = true;
    }

    pub fn undefined(&mut self) {
        self.undefined = true;
    }

    /// Call it after each equation.
    pub fn name_doubt(&mut self, equation: &str) {
        if self.doubtful.is_none() && (self.condition || self.undefined) {
            self.doubtful = Some(equation.into());
        }
    }

    /// The doubts about rows that have left the model.
    pub fn open(&self) -> Open {
        Open {
            undecided: self.uncertain.clone(),
            missed: self.missed.clone(),
            doubtful: self.doubtful.clone(),
        }
    }

    /// How far apart the sides of a row without variables are, if it holds
    /// within the tolerance here.
    pub fn eliminated(
        &mut self,
        ops: &[Step],
        cols: &[Column],
        sense: &str,
        line: usize,
        name: &str,
    ) -> Result<f64> {
        match holds(sense, bounds(ops, cols)) {
            Verdict::Holds([lo, hi]) => {
                return Ok(match sense {
                    "l" => hi,
                    "g" => -lo,
                    _ => hi.max(-lo),
                });
            }
            _ if holds_as_written(sense, ops, cols) => (),
            // The row itself may be absent. The verdict is withheld later.
            Verdict::Violated(_) if self.condition => self.broken = Some(name.into()),
            Verdict::Violated(gap) => {
                return Err(Diagnostic::eval(line, violated(name, gap)));
            }
            Verdict::Unknown => self.uncertain.push(name.into()),
        }
        Ok(0.)
    }

    /// The value of a row that `eliminated` could not decide.
    pub fn computed(&mut self, sense: &str, value: f64, name: &str) {
        let off = match sense {
            "l" => value,
            "g" => -value,
            _ => value.abs(),
        };
        let broken = self.broken.as_ref();
        let undecided = broken
            .or(self.uncertain.last())
            .is_some_and(|last| last == name);
        if undecided && off > 1e-6 && self.missed.as_ref().is_none_or(|(_, other)| off > *other) {
            self.missed = Some((name.into(), off));
        }
    }

    pub fn check(&mut self, p: &Problem, objective: bool, name: impl Fn(&Row) -> String) {
        let fixed = std::cell::OnceCell::new();
        for (i, row) in p.rows.iter().enumerate() {
            if row.sense == "n" || row.pair.is_some() {
                continue;
            }
            if !only_fixed(p, row) {
                continue;
            }
            match holds(row.sense, bounds(&row.expression, &p.cols)) {
                Verdict::Violated(_) | Verdict::Unknown
                    if holds_as_written(row.sense, &row.expression, &p.cols) => {}
                Verdict::Violated(gap) => {
                    self.infeasible = Some(violated(&name(row), gap));
                    return;
                }
                Verdict::Unknown => self.uncertain.push(name(row)),
                Verdict::Holds([lo, hi]) if lo == hi => {
                    let x = fixed.get_or_init(|| {
                        p.cols
                            .iter()
                            .map(|v| if v.lo == v.up { v.lo } else { 0. })
                            .collect::<Vec<_>>()
                    });
                    if row.residual(x).ok() == Some(lo) {
                        continue;
                    }
                }
                Verdict::Holds(_) => (),
            }
            // An optimization solver must not reject a certified row
            // because it evaluated rounded coefficients instead. Square
            // systems count every row and keep their original senses.
            if objective {
                self.free.push((i, row.sense));
            }
        }
    }

    pub fn solve(
        &self,
        p: &mut Problem,
        run: impl FnOnce(&Problem, Option<&str>) -> Result<Solution>,
    ) -> Result<Solution> {
        for &(i, _) in &self.free {
            p.rows[i].sense = "n";
        }
        let candidate = run(p, self.infeasible.as_deref());
        for &(i, sense) in &self.free {
            p.rows[i].sense = sense;
        }
        let mut out = candidate?;
        let unknown = match out.model_status {
            1 | 2 | 3 | 8 | 16 => !self.uncertain.is_empty() || self.condition || self.undefined,
            4 | 5 | 10 => self.condition || self.undefined,
            17..=19 => self.undefined,
            _ => false,
        };
        if unknown {
            out.model_status = 7;
            out.solve_status = 4;
            if !self.uncertain.is_empty() {
                let rows = &self.uncertain[..self.uncertain.len().min(5)];
                out.unconfirmed(&format!(
                    "{} with only fixed variables or terms that cancel cannot be checked to 1e-6, \
                     because terms are too large or cancel, or a function jumps: scale the model",
                    rows.join(", ")
                ));
            }
            if self.condition {
                out.unconfirmed(
                    "terms cancel in a condition, so rounding may have left out a row or added \
                     one: compare with a small tolerance instead of 0",
                );
                out.bound = None;
                out.gap = None;
            }
        }
        if let Some((name, off)) = self.missed.as_ref().filter(|_| out.model_status == 7) {
            out.model_status = 6;
            if out.silent() {
                out.message += out.ending();
            }
            out.message += "; ";
            out.message += &format!(
                "the point violates {name} by {}",
                crate::listing::solve::scientific(*off, 3)
            );
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::{Binary, Function, Number};

    #[test]
    fn cancellation_keeps_column_identities_and_one_sided_bounds() {
        let x = Step::Column(0);
        let y = Step::Column(1);
        let create = |lo, up| crate::generate::Column {
            name: "x".into(),
            key: vec![],
            lo,
            up,
            initial: 0.,
            integer: false,
        };
        let cols = [create(2., f64::INFINITY), create(f64::NEG_INFINITY, -2.)];
        assert_eq!(
            bounds(&[x, y, Binary(Op::Sub)], &cols),
            Some([4., f64::INFINITY])
        );
        assert_eq!(bounds(&[x, x, Binary(Op::Sub)], &cols), Some([0., 0.]));
        assert!(matches!(
            holds("e", bounds(&[x, y, Binary(Op::Add)], &cols)),
            Verdict::Unknown
        ));
    }
    #[test]
    #[cfg(feature = "native")]
    fn variable_cancellation_stays_inside_the_function() {
        if !opengams_native::precise::available() {
            return;
        }
        let cols = [Column {
            name: "x".into(),
            key: vec![],
            lo: -1.,
            up: 1.,
            initial: 0.,
            integer: false,
        }];
        let x = Step::Column(0);
        let sqrt = Function("sqrt");
        let sub = Binary(Op::Sub);
        assert_eq!(bounds(&[x, x, sub, sqrt], &cols), Some([0., 0.]));
        assert!(bounds(&[x, sqrt, x, sqrt, sub], &cols).is_none());
    }
    #[test]
    fn written_infinities_settle_a_comparison() {
        let inf = Number(f64::INFINITY);
        let (add, sub) = (Binary(Op::Add), Binary(Op::Sub));
        let (mul, div) = (Binary(Op::Mul), Binary(Op::Div));
        let one = Number(1.);
        let check = |ops: &[Step]| extended_difference(ops);
        assert_eq!(check(&[inf, one, add, inf, sub]), Some([0., 0.]));
        assert_eq!(
            check(&[inf, one, sub, Number(3.), sub]),
            Some([f64::INFINITY; 2])
        );
        assert_eq!(
            check(&[one, inf, Number(-2.), mul, sub]),
            Some([f64::INFINITY; 2])
        );
        assert_eq!(check(&[one, inf, div, one, sub]), Some([-1., -1.]));
        // Undefined, or the sign of a cancelled factor is unknown.
        assert!(check(&[inf, inf, sub, one, sub]).is_none());
        assert!(check(&[inf, one, one, sub, mul, one, sub]).is_none());
    }
    #[test]
    fn lost_units_do_not_cross_discontinuities() {
        let ops = [
            Number(1e16),
            Number(1.),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
            Function("round"),
        ];
        assert!(matches!(holds("e", bounds(&ops, &[])), Verdict::Unknown));
        assert_eq!(gap_text(0.000010000000125), "1e-05");
        assert_eq!(gap_text(0.123456789), "0.123457");
        assert_eq!(gap_text(100000.), "100000");
    }
    #[test]
    fn ordinary_arithmetic_neither_cancels_nor_loses_a_term() {
        let [add, sub, mul, div] = [Op::Add, Op::Sub, Op::Mul, Op::Div].map(Binary);
        let n = Number;
        for (ops, expected) in [
            (vec![n(1. / 7.), n(2. / 7.), add, n(4. / 7.), add], true),
            (vec![n(1.), n(3.), div, n(3.), mul], true),
            (vec![n(0.), n(1e16), add], true),
            (vec![n(0.3), n(0.2), sub], true),
            (vec![n(0.3), n(0.1), n(3.), mul, sub], false),
            (vec![n(1e16), n(1.), add], false),
            (vec![n(1.), n(0.3), n(0.3), sub, div], false),
            (vec![n(1.), n(f64::INFINITY), add], false),
            (vec![n(2.), Function("sqrt")], false),
            (vec![n(2.), n(2.), Binary(Op::Pow)], false),
        ] {
            assert_eq!(ordinary(&ops), expected, "{ops:?}");
        }
    }
}
