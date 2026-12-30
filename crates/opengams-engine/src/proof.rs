//! Rebuild affine expressions over exact rationals from the saved source
//! operations. No rounded coefficient, collected constant or solver activity
//! participates in deciding whether the equation as written holds.
use crate::algebra::Step;
use crate::arithmetic::Op;
#[cfg(feature = "native")]
use crate::error::{Diagnostic, Result};
#[cfg(feature = "native")]
use crate::generate::Problem;
use crate::rational::Q;
use num_traits::{One, Signed, ToPrimitive, Zero};
use std::collections::BTreeMap;

#[cfg(feature = "native")]
pub mod certificate;
#[cfg(feature = "native")]
pub(crate) mod curvature;
#[cfg(feature = "native")]
pub(crate) mod exact_lp;
#[cfg(feature = "native")]
mod feasibility;
#[cfg(feature = "native")]
pub(crate) mod form;
#[cfg(feature = "native")]
pub mod quadratic;
#[cfg(feature = "native")]
pub(crate) use feasibility::{RowLimits, RowSlack};
#[cfg(feature = "native")]
pub(crate) mod uncertainty;

mod constants;
#[cfg(feature = "native")]
pub(crate) use constants::without_constant_rows;
pub(crate) use constants::{Decisions, ordinary, settles, sign};

/// Find an affine equality that still fixes the objective after fixing
/// columns and reconstructing all coefficients of the original equation.
/// The reported marginal comes from the same collected row as in IPOPT.
#[cfg(feature = "native")]
pub(crate) fn constant_objective(p: &Problem) -> Option<(usize, f64)> {
    p.rows.iter().enumerate().find_map(|(i, row)| {
        if row.sense != "e" {
            return None;
        }
        let slope = *row.affine.as_ref()?.terms.get(&0)?;
        let price = 1. / slope;
        if !price.is_finite() {
            return None;
        }
        let ops: Vec<_> = row
            .expression
            .iter()
            .map(|&s| match s {
                Step::Column(j) if p.cols[j].lo == p.cols[j].up => Step::Number(p.cols[j].lo),
                _ => s,
            })
            .collect();
        let terms = Exact::rebuild(&ops)?.coefficients;
        (terms.len() == 1 && terms.get(&0).is_some_and(|c| !c.is_zero())).then_some((i, price))
    })
}

const MAX_BITS: u64 = 32_768;
fn rational(x: f64) -> Option<Q> {
    Q::from_float(x)
}
pub(crate) fn decimal(value: f64) -> Option<Q> {
    if !value.is_finite() {
        return None;
    }
    if value.fract() == 0.0 && value.abs() <= 9_007_199_254_740_992.0 {
        return rational(value);
    }
    let text = serde_json::to_string(&value).ok()?;
    let (mantissa, exponent) = text.split_once(['e', 'E']).unwrap_or((&text, "0"));
    let digits = mantissa.split_once('.').map_or(0, |(_, s)| s.len() as i32);
    let power = exponent.parse::<i32>().ok()? - digits;
    let n: i64 = mantissa.replace('.', "").parse().ok()?;
    Some(Q::from_integer(n.into()) * Q::from_integer(10.into()).pow(power))
}

fn small(x: &Q) -> bool {
    x.bits() <= MAX_BITS
}

#[derive(Default, Debug)]
struct Exact {
    offset: Q,
    coefficients: BTreeMap<usize, Q>,
}
/// The root of a square of a rational number.
fn square_root(x: &Q) -> Option<Q> {
    if x.is_negative() {
        return None;
    }
    let root = Q::from_integer(x.numer().sqrt()) / Q::from_integer(x.denom().sqrt());
    (root.pow(2) == *x).then_some(root)
}

/// The points at which an elementary function is known without rounding.
fn special_value(name: &str, x: &Q) -> Option<Q> {
    match name {
        "sqrt" => square_root(x),
        "sin" | "tan" | "arcsin" | "arctan" | "sinh" | "tanh" if x.is_zero() => Some(Q::zero()),
        "cos" | "cosh" | "exp" if x.is_zero() => Some(Q::one()),
        "errorf" if x.is_zero() => Q::from_float(0.5),
        "log" | "log2" | "log10" if x.is_one() => Some(Q::zero()),
        _ => None,
    }
}

impl Exact {
    fn number(x: Q) -> Self {
        Self {
            offset: x,
            ..Self::default()
        }
    }
    fn column(j: usize) -> Self {
        Self {
            offset: Q::zero(),
            coefficients: BTreeMap::from([(j, Q::one())]),
        }
    }
    fn constant(&self) -> bool {
        self.coefficients.is_empty()
    }
    fn scale(mut self, factor: &Q) -> Option<Self> {
        if factor.is_zero() {
            return Some(Self::default());
        }
        self.offset *= factor;
        if !small(&self.offset) {
            return None;
        }
        for x in self.coefficients.values_mut() {
            *x *= factor;
            if !small(x) {
                return None;
            }
        }
        Some(self)
    }
    fn add(mut self, other: Self, subtract: bool) -> Option<Self> {
        if subtract {
            self.offset -= other.offset;
        } else {
            self.offset += other.offset;
        }
        if !small(&self.offset) {
            return None;
        }
        for (j, a) in other.coefficients {
            let value = self.coefficients.entry(j).or_default();
            if subtract {
                *value -= a;
            } else {
                *value += a;
            }
            if !small(value) {
                return None;
            }
            if value.is_zero() {
                self.coefficients.remove(&j);
            }
        }
        Some(self)
    }
    fn operation(self, op: Op, b: Self) -> Option<Self> {
        match op {
            Op::Add | Op::Sub => self.add(b, op == Op::Sub),
            Op::Mul if b.constant() => self.scale(&b.offset),
            Op::Mul if self.constant() => b.scale(&self.offset),
            Op::Div if b.constant() && !b.offset.is_zero() => self.scale(&b.offset.recip()),
            Op::SignPow if b.constant() && b.offset.is_one() => Some(self),
            Op::SignPow if self.constant() && b.constant() && b.offset.is_positive() => {
                let sign = self.offset.signum();
                let a = Self::number(self.offset.abs());
                a.operation(Op::Pow, b)?.scale(&sign)
            }
            Op::Pow if b.constant() && b.offset.is_one() => Some(self),
            Op::Pow if b.constant() && b.offset.is_zero() => Some(Self::number(Q::one())),
            Op::Pow
                if b.constant()
                    && self.constant()
                    && Q::from_float(0.5).as_ref() == Some(&b.offset) =>
            {
                square_root(&self.offset).map(Self::number)
            }
            Op::Pow if b.constant() && self.constant() && b.offset.is_integer() => {
                let power = b.offset.to_integer().to_i32()?;
                if !(-32..=32).contains(&power) || power < 0 && self.offset.is_zero() {
                    return None;
                }
                let x = self.offset.pow(power);
                small(&x).then(|| Self::number(x))
            }
            _ => None,
        }
    }
    /// Rebuild decimal coefficients for the LP proof. When an elementary
    /// constant is irrational the linear solver sees its rounded value,
    /// as in written_row. Both changed() and verify_export() independently
    /// revisit the full, unrounded expression before accepting any claim.
    #[cfg(feature = "native")]
    fn written(row: &crate::generate::Row) -> Option<Self> {
        if let Some(form) = Self::with_numbers(&row.expression, decimal) {
            return Some(form);
        }
        Self::collected(row.affine.as_ref()?)
    }

    /// The collected coefficients, each read as its shortest decimal.
    #[cfg(feature = "native")]
    fn collected(a: &crate::algebra::Affine) -> Option<Self> {
        Some(Self {
            offset: decimal(a.constant)?,
            coefficients: a
                .terms
                .iter()
                .map(|(&j, &c)| Some((j, decimal(c)?)))
                .collect::<Option<_>>()?,
        })
    }

    fn rebuild(ops: &[Step]) -> Option<Self> {
        Self::with_numbers(ops, rational)
    }
    fn with_numbers(ops: &[Step], read: fn(f64) -> Option<Q>) -> Option<Self> {
        let mut stack: Vec<Self> = Vec::new();
        let mut budget = ops.len().saturating_mul(8);
        for (i, &op) in ops.iter().enumerate() {
            let x = match op {
                Step::Number(x) => Self::number(read(x)?),
                Step::Column(j) => Self::column(j),
                // Dropped columns still have separate identities. Unless
                // their terms really cancel, verification must not pass.
                Step::Absent(j) => Self::column(usize::MAX - j),
                Step::Neg => stack.pop()?.scale(&-Q::one())?,
                Step::Binary(op) => {
                    let b = stack.pop()?;
                    stack.pop()?.operation(op, b)?
                }
                Step::SmoothMin(sine) => {
                    let mu = stack.pop()?;
                    let b = stack.pop()?;
                    let a = stack.pop()?;
                    if !mu.constant() || !a.constant() || !b.constant() || mu.offset.is_negative() {
                        return None;
                    }
                    let d = &a.offset - &b.offset;
                    if d.abs() >= mu.offset {
                        if d.is_negative() { a } else { b }
                    } else if sine {
                        return None;
                    } else {
                        let n = |x: i32| Q::from_integer(x.into());
                        let z2 = (d / &mu.offset).pow(2);
                        let h = (n(3) + &z2 * (n(6) - &z2)) / n(8);
                        let value = (a.offset + b.offset - mu.offset * h) / n(2);
                        if !small(&value) {
                            return None;
                        }
                        Self::number(value)
                    }
                }
                Step::Extremum(minimum) => {
                    let b = stack.pop()?;
                    let a = stack.pop()?;
                    if !a.constant() || !b.constant() {
                        return None;
                    }
                    if (a.offset < b.offset) == minimum {
                        a
                    } else {
                        b
                    }
                }
                Step::Function(name) => {
                    let a = stack.pop()?;
                    if !a.constant() {
                        return None;
                    }
                    let value = match name {
                        "abs" => a.offset.abs(),
                        "sign" => a.offset.signum(),
                        "floor" => a.offset.floor(),
                        "ceil" => a.offset.ceil(),
                        "trunc" => a.offset.trunc(),
                        "round" => a.offset.round(),
                        "frac" => a.offset.fract(),
                        "sqr" => a.offset.pow(2),
                        _ => special_value(name, &a.offset)?,
                    };
                    if !small(&value) {
                        return None;
                    }
                    Self::number(value)
                }
            };
            // A rational equality cannot stand in for the whole interval
            // when binary64 evaluation crossed a discontinuity.
            if op.discontinuous() {
                let rounded = crate::algebra::activity::data_value(&ops[..=i], &mut budget)?;
                if !x.constant() || x.offset != read(rounded)? {
                    return None;
                }
            }
            stack.push(x);
        }
        if stack.len() != 1 {
            return None;
        }
        stack.pop()
    }
    fn value(&self, mut read: impl FnMut(usize) -> Option<Q>) -> Option<Q> {
        let mut value = self.offset.clone();
        for (&j, coeff) in &self.coefficients {
            value += coeff * read(j)?;
            if !small(&value) {
                return None;
            }
        }
        Some(value)
    }
}

/// Enclose an affine row over a box, treating each occurrence of a
/// variable independently. Combining x - x here would silently change
/// the interval of the original expression. The NLP iteration budget
/// uses this as a check on the extrema of the collected row.
#[cfg(feature = "native")]
pub(crate) fn affine_box(steps: &[Step], bounds: &[[f64; 2]]) -> Option<[f64; 2]> {
    let mut ops = steps.to_vec();
    let mut columns = Vec::new();
    for op in &mut ops {
        match op {
            Step::Column(j) => {
                columns.push(*j);
                *j = columns.len() - 1;
            }
            Step::Absent(_) => return None,
            _ => (),
        }
    }
    interval_of(&Exact::rebuild(&ops)?, |j| {
        bounds.get(*columns.get(j)?).copied()
    })
}
fn interval_of(written: &Exact, bounds: impl Fn(usize) -> Option<[f64; 2]>) -> Option<[f64; 2]> {
    let mut ends = [0.0_f64; 2];
    for (i, end) in ends.iter_mut().enumerate() {
        let mut v = written.offset.clone();
        let outward = if i == 0 {
            f64::NEG_INFINITY
        } else {
            f64::INFINITY
        };
        for (&j, c) in &written.coefficients {
            let at = i ^ usize::from(c.is_negative());
            let x = bounds(j)?[at];
            if x.is_infinite() {
                if (c.is_negative() ^ x.is_sign_negative()) != outward.is_sign_negative() {
                    return None;
                }
                *end = outward;
                break;
            }
            v += c * rational(x)?;
            if !small(&v) {
                return None;
            }
        }
        if !end.is_infinite() {
            *end = outward_pair(&v)?[i];
        }
    }
    Some(ends)
}

/// Whether the row is a sum of numbers and columns with exact factors.
pub fn is_exact_affine(ops: &[Step]) -> bool {
    Exact::rebuild(ops).is_some()
}

/// A discarded column is arbitrary. It is safe to remove it only if
/// its coefficient cancels over exact rationals in the original row.
#[cfg(feature = "native")]
pub fn affine_enclosure(ops: &[Step], x: &[f64]) -> Option<[f64; 2]> {
    let exact = Exact::rebuild(ops)?.value(|j| rational(*x.get(j)?))?;
    outward_pair(&exact)
}

/// Check the point over every possible value of an omitted column.
/// A lost coefficient can move the residual in either direction. Keep
/// repeated occurrences tied to the same value in the original row.
#[cfg(feature = "native")]
pub(crate) fn written_range(
    p: &Problem,
    row: &crate::generate::Row,
    x: &[f64],
) -> Option<[f64; 2]> {
    if p.omitted.is_empty()
        || !row
            .expression
            .iter()
            .any(|op| matches!(op, Step::Absent(_)))
    {
        return row.interval(x);
    }
    let Some(original) = Exact::rebuild(&row.expression) else {
        return crate::tape::enclosure::original_in_box(&row.expression, x, &p.omitted);
    };
    interval_of(&original, |j| {
        if j < p.cols.len() {
            Some([*x.get(j)?; 2])
        } else {
            p.omitted.get(&(usize::MAX - j)).copied()
        }
    })
}
fn outward_pair(exact: &Q) -> Option<[f64; 2]> {
    let v = exact.to_f64()?;
    let rounded = rational(v)?;
    Some([
        if &rounded > exact { v.next_down() } else { v },
        if &rounded < exact { v.next_up() } else { v },
    ])
}

/// The value of a function if it is a fraction, for example sqr(0) or
/// cos(0). None for all others and outside the domain.
fn exact_function(step: Step, arguments: &[Q]) -> Option<Q> {
    match (step, arguments) {
        (Step::Extremum(true), [a, b]) => Some(a.min(b).clone()),
        (Step::Extremum(false), [a, b]) => Some(a.max(b).clone()),
        // The last argument comes first.
        (Step::Binary(Op::SignPow), [n, x]) if x.is_zero() && n.is_positive() => Some(Q::zero()),
        (Step::Function(name), [x]) => match name {
            "sqr" => Some(x * x),
            "abs" => Some(x.abs()),
            "sign" => Some(x.signum()),
            "sqrt" | "sin" | "tan" | "sinh" | "tanh" | "arctan" if x.is_zero() => Some(Q::zero()),
            "exp" | "cos" | "cosh" if x.is_zero() => Some(Q::one()),
            "log" if x.is_one() => Some(Q::zero()),
            _ => None,
        },
        _ => None,
    }
}

/// A dropped column may still occur below a nonlinear operator in the
/// original expression. Track its exact multiple through sums and through
/// products with constants. Only substitute zero if it cancels *before* every other
/// operation, independent of all remaining variables. Other expressions
/// retain Absent markers and cannot certify a point by substitution.
pub fn remove_additive_cancellations(steps: &mut [Step]) {
    if !steps.iter().any(|op| matches!(op, Step::Absent(_))) {
        return;
    }
    // A literal zero times an omitted variable is identically zero.
    // Both operands must be leaves. In particular this does not remove
    // a domain check such as log(absent) or a rounded zero coefficient.
    for i in 2..steps.len() {
        if steps[i] != Step::Binary(Op::Mul) {
            continue;
        }
        match (steps[i - 2], steps[i - 1]) {
            (Step::Number(0.), Step::Absent(_)) => steps[i - 1] = Step::Number(0.),
            (Step::Absent(_), Step::Number(0.)) => steps[i - 2] = Step::Number(0.),
            _ => (),
        }
    }
    // The multiple of each omitted column, and the value of a constant.
    // With a rate r fixed at 1, r*w - w is 0 for any w.
    type Part = (BTreeMap<usize, Q>, Option<Q>);
    let kept = |x: Q| small(&x).then_some(x);
    let mut stack: Vec<Part> = Vec::new();
    // Columns with the power 0, which is 1. As 0 they would give 0**0.
    let mut ones = std::collections::BTreeSet::new();
    for &step in steps.iter() {
        let value = match step {
            Step::Number(x) => (BTreeMap::new(), rational(x).and_then(kept)),
            Step::Column(_) => (BTreeMap::new(), None),
            Step::Absent(j) => (BTreeMap::from([(j, Q::one())]), None),
            Step::Neg => {
                let Some((mut a, v)) = stack.pop() else {
                    return;
                };
                for c in a.values_mut() {
                    *c = -&*c;
                }
                (a, v.map(|v| -v))
            }
            Step::Binary(op @ (Op::Add | Op::Sub)) => {
                let (Some((b, w)), Some((mut a, v))) = (stack.pop(), stack.pop()) else {
                    return;
                };
                for (j, c) in b {
                    let slot = a.entry(j).or_default();
                    *slot += if op == Op::Add { c } else { -c };
                    if slot.is_zero() {
                        a.remove(&j);
                    } else if !small(slot) {
                        return;
                    }
                }
                let sum = v
                    .zip(w)
                    .and_then(|(v, w)| kept(if op == Op::Add { v + w } else { v - w }));
                (a, sum)
            }
            Step::Binary(op @ (Op::Mul | Op::Div)) => {
                let (Some((b, w)), Some((a, v))) = (stack.pop(), stack.pop()) else {
                    return;
                };
                let by = |parts: BTreeMap<usize, Q>, factor: Option<&Q>| {
                    if parts.is_empty() {
                        return Some(parts);
                    }
                    let factor = factor?;
                    if factor.is_zero() {
                        return Some(BTreeMap::new());
                    }
                    let scaled = parts.into_iter().map(|(j, c)| (j, c * factor));
                    let scaled: BTreeMap<_, _> = scaled.collect();
                    scaled.values().all(small).then_some(scaled)
                };
                if !a.is_empty() && !b.is_empty() || op == Op::Div && !b.is_empty() {
                    return;
                }
                let w = if op == Op::Div {
                    w.filter(|w| !w.is_zero()).map(|w| w.recip())
                } else {
                    w
                };
                let (Some(mut a), Some(b)) = (by(a, w.as_ref()), by(b, v.as_ref())) else {
                    return;
                };
                a.extend(b);
                // Every finite value times 0 is 0. No operation is taken
                // out, so 0*log(-1) and 0*(1/0) stay undefined.
                let zero = [&v, &w].iter().any(|v| v.as_ref().is_some_and(Q::is_zero));
                let product = if zero {
                    Some(Q::zero())
                } else {
                    v.zip(w).and_then(|(v, w)| kept(v * w))
                };
                (a, product)
            }
            Step::Binary(Op::Pow) => {
                let (Some((b, w)), Some((a, v))) = (stack.pop(), stack.pop()) else {
                    return;
                };
                if !b.is_empty() {
                    return;
                }
                let zero = |v: &Option<Q>| v.as_ref().is_some_and(Q::is_zero);
                if zero(&w) {
                    ones.extend(a.into_keys());
                    (BTreeMap::new(), Some(Q::one()))
                } else if !a.is_empty() {
                    return;
                } else {
                    // Only what is exact: 0**w for a positive w, and 1**w.
                    let same = zero(&v) && w.is_some_and(|w| w.is_positive())
                        || v.as_ref().is_some_and(Q::is_one);
                    (BTreeMap::new(), v.filter(|_| same))
                }
            }
            other => {
                let count = match other {
                    Step::Function(_) => 1,
                    Step::SmoothMin(_) => 3,
                    _ => 2,
                };
                let mut arguments = Vec::with_capacity(count);
                for _ in 0..count {
                    let Some((a, v)) = stack.pop() else {
                        return;
                    };
                    if !a.is_empty() {
                        return;
                    }
                    arguments.push(v);
                }
                let arguments: Option<Vec<_>> = arguments.into_iter().collect();
                let value = arguments.and_then(|v| exact_function(other, &v));
                (BTreeMap::new(), value.and_then(kept))
            }
        };
        stack.push(value);
    }
    if stack.len() == 1 && stack[0].0.is_empty() {
        for step in steps {
            if let Step::Absent(j) = step {
                *step = Step::Number(if ones.contains(j) { 1. } else { 0. });
            }
        }
    }
}

/// Restore the slopes of an affine equation before coefficient collection.
#[cfg(feature = "native")]
pub fn slopes(steps: &[Step]) -> Option<Vec<(usize, f64)>> {
    Exact::rebuild(steps)?
        .coefficients
        .into_iter()
        .filter(|(_, v)| !v.is_zero())
        .map(|(j, g)| {
            // The search consumes the midpoint of the two outward
            // binary64 endpoints. It can differ by one ulp from a
            // conversion directly to the nearest representable value.
            let [lo, hi] = outward_pair(&g)?;
            let slope = if lo == hi { lo } else { lo * 0.5 + hi * 0.5 };
            slope.is_finite().then_some((j, slope))
        })
        .collect()
}

/// Every operation in an exactly reconstructed affine expression is
/// defined for all finite inputs, including any removed column. No
/// particular value is being substituted for that column here.
#[cfg(feature = "native")]
pub fn defined_affine(ops: &[Step]) -> bool {
    Exact::rebuild(ops).is_some()
}

/// A remainder is one step, not a division rounded to binary64 followed
/// by an independent truncation. For example, 1 % 0.1 is just below 0.1.
pub(crate) fn exact_remainder(x: f64, y: f64, value: f64) -> bool {
    let (Some(a), Some(b), Some(r)) = (rational(x), rational(y), rational(value)) else {
        return false;
    };
    !b.is_zero() && &a - (&a / &b).trunc() * b == r
}

/// A rounded zero must not erase a column from the original equation.
pub fn exactly_zero(ops: &[Step]) -> bool {
    if let [Step::Number(x)] = ops {
        return *x == 0.;
    }
    Exact::rebuild(ops).is_some_and(|x| x.constant() && x.offset.is_zero())
}

fn violates(sense: &str, v: &Q, tol: &Q) -> bool {
    match sense {
        "l" => v > tol,
        "g" => v < &-tol,
        "e" => v.abs() > *tol,
        _ => false,
    }
}

#[cfg(feature = "native")]
mod linear {
    use super::*;
    use crate::results::Solution;

    /// A solver can prove the wrong linear model infeasible just as it can
    /// optimize the wrong model. Compare *coefficients* even without a point.
    pub fn changed(p: &Problem, primal: &[f64]) -> Result<bool> {
        // Recognize a sum or difference of distinct literal multiples and
        // one small literal offset. The affine reconstruction already
        // checked the stack. Counting the variable occurrences against
        // its distinct columns excludes repetitions and cancellation.
        // A folded negative number may have come from unary arithmetic,
        // so leave it to the ordinary interval guard.
        fn literal_row(mut ops: &[Step], columns: usize) -> bool {
            let mut terms = 0;
            let mut offset = false;
            while !ops.is_empty() {
                ops = match ops {
                    [
                        Step::Number(k),
                        Step::Column(_),
                        Step::Binary(Op::Mul),
                        rest @ ..,
                    ] if *k > 0. && k.is_normal() => {
                        terms += 1;
                        rest
                    }
                    [Step::Column(_), rest @ ..] => {
                        terms += 1;
                        rest
                    }
                    [Step::Number(k), rest @ ..] if !offset && (0.0..=1e6).contains(k) => {
                        offset = true;
                        rest
                    }
                    [Step::Binary(Op::Add | Op::Sub), rest @ ..] => rest,
                    _ => return false,
                };
            }
            offset && terms == columns
        }
        let mut origin = None;
        for row in &p.rows {
            if row.sense == "n" {
                continue;
            }
            let uncertain =
                || Diagnostic::gap(row.line, "cannot bound rounding in the original equation");
            let a = row.affine.as_ref().ok_or_else(uncertain)?;
            let mut constant = rational(a.constant).ok_or_else(uncertain)?;
            let mut largest = a.constant.abs();
            let mut norm = 0.0_f64;
            let mut extent = 0.0_f64;
            for (&j, &coef) in &a.terms {
                let col = &p.cols[j];
                let start = if col.initial == 0.0 { 1.0 } else { col.initial };
                let x = primal
                    .get(j)
                    .copied()
                    .unwrap_or(start.max(col.lo).min(col.up));
                largest = largest.max((x * coef).abs());
                norm = norm.max(coef.abs());
                extent = extent.max(x.abs());
                if col.lo == col.up {
                    constant += rational(coef).ok_or_else(uncertain)?
                        * rational(col.lo).ok_or_else(uncertain)?;
                }
            }
            let mut slack = 1e-6_f64.max(1e-9 * largest);
            if norm > 0.0 && norm < 1.0 {
                slack = slack.min(norm * 1e-6_f64.max(1e-9 * extent));
            }
            let Some(mut original) = Exact::rebuild(&row.expression) else {
                if !quadratic::affine_agreement(
                    p,
                    row,
                    constant.to_f64().ok_or_else(uncertain)?,
                    slack,
                )
                .ok_or_else(uncertain)?
                {
                    return Ok(true);
                }
                continue;
            };
            for (&j, wanted) in &original.coefficients {
                let Some(col) = p.cols.get(j) else {
                    return Ok(true);
                };
                if col.lo == col.up {
                    original.offset += wanted * rational(col.lo).ok_or_else(uncertain)?;
                    continue;
                }
                let have = a.terms.get(&j).copied().unwrap_or(0.0);
                // A sign change can remove every improving direction
                // even when its activity is smaller than the row slack.
                if wanted.is_positive() != (have > 0.) || wanted.is_negative() != (have < 0.) {
                    return Ok(true);
                }
                let error = (wanted - rational(have).ok_or_else(uncertain)?)
                    .abs()
                    .to_f64()
                    .ok_or_else(uncertain)?;
                if error > 1e-12 * have.abs() && error * col.lo.abs().max(col.up.abs()) > slack {
                    return Ok(true);
                }
            }
            for (&j, coef) in &a.terms {
                let col = &p.cols[j];
                if col.lo != col.up && !original.coefficients.contains_key(&j) && *coef != 0. {
                    return Ok(true);
                }
            }
            // For a small slope, even the spacing of the floating-point
            // endpoints of the decimal constant can exceed the slack.
            // Substitute zero only after establishing affinity above.
            let value = constant.to_f64().ok_or_else(uncertain)?;
            if slack < crate::generate::residual::ulp(value).max(1e-20) {
                let x = origin.get_or_insert_with(|| {
                    p.cols
                        .iter()
                        .map(|v| if v.lo == v.up { v.lo } else { 0. })
                        .collect::<Vec<_>>()
                });
                // Even a decimal interval much narrower than one ulp may
                // straddle the exact binary offset. Try more digits before
                // rejecting it, with the same slack and outward rounding.
                let exceeds = |ends: [f64; 2]| ends.into_iter().any(|v| (v - value).abs() > slack);
                if crate::decimal::interval(&row.expression, x).is_some_and(exceeds)
                    && (original.offset != constant
                        || !literal_row(&row.expression, original.coefficients.len())
                        || p.cols.iter().any(|v| v.lo == v.up)
                        || crate::decimal::refined_interval(&row.expression, x).is_none_or(exceeds))
                {
                    return Ok(true);
                }
            }
            if (original.offset - constant).abs() > rational(slack).ok_or_else(uncertain)? {
                return Ok(true);
            }
        }
        Ok(false)
    }

    /// Large decimal coefficients that balance as written can miss by
    /// several units in the last place once each is rounded to binary.
    /// The program contains the decimals. A row holds if its source does
    /// for them exactly, without a tolerance. Collecting terms can round
    /// again, so the collected row is no better witness.
    pub(crate) fn holds_as_written(row: &crate::generate::Row, x: &[f64]) -> bool {
        Exact::with_numbers(&row.expression, decimal)
            .and_then(|f| f.value(|j| decimal(*x.get(j)?)))
            .is_some_and(|v| !violates(row.sense, &v, &Q::zero()))
    }

    // Test both the original and the generated equation in exact binary
    // arithmetic. Each residual gets only its own directional allowance.
    //
    // This is a feasibility gate, never a proof of optimality. LP callers
    // must first obtain a rational dual bound (Certificate::lp) or exact
    // stationarity (exact_lp::solve). Multiplying rounded prices by binary
    // residuals again can create a fictitious gap in a perfectly certified
    // basis, e.g. a multiplier of 1e11 on a row with slope 1e-11.
    pub fn verify_export(
        p: &Problem,
        result: &Solution,
        maximize: bool,
        line: usize,
    ) -> Result<()> {
        let gap = |why: &str| {
            Diagnostic::gap(line, format!("linear solution failed verification: {why}"))
        };
        let q = |x| rational(x).ok_or_else(|| gap("non-finite value"));
        let tol = q(1e-7)?;
        let integer = p.cols.iter().any(|v| v.integer);
        if p.cols.len() != result.primal.len()
            || result.levels.len() != p.rows.len()
            || p.cols.is_empty()
        {
            return Err(gap("incomplete primal vector"));
        }
        let x = result
            .primal
            .iter()
            .map(|&v| q(v))
            .collect::<Result<Vec<_>>>()?;
        let objective = q(result.objective.ok_or_else(|| gap("missing objective"))?)?;
        if objective != x[0] {
            return Err(gap("objective column"));
        }
        for (v, value) in p.cols.iter().zip(&x) {
            if (v.lo.is_finite() && value < &(q(v.lo)? - &tol))
                || (v.up.is_finite() && value > &(q(v.up)? + &tol))
            {
                return Err(gap("column bound"));
            }
            if v.integer && (value - value.round()).abs() > tol {
                return Err(gap("integrality"));
            }
        }
        if !integer
            && (result.reduced.len() != p.cols.len()
                || result.reduced.iter().any(|a| !a.is_finite()))
        {
            return Err(gap("invalid reduced costs"));
        }
        for (i, row) in p.rows.iter().enumerate() {
            if row.sense == "n" {
                // A free row must retain a well-defined value. It has no
                // residual constraint and its multiplier has to vanish.
                if !row.residual(&result.primal)?.is_finite()
                    || !integer && result.duals.get(i) != Some(&0.)
                {
                    return Err(gap("invalid free row"));
                }
                continue;
            }
            let size = RowSlack::new(p, row, &result.primal, integer)
                .ok_or_else(|| gap("invalid coefficient or point"))?;
            let allowed = |v: &Q| q(size.allowed(1e-7, v.is_positive()));
            let check = |v: &Q, equation: &str| -> Result<()> {
                if violates(row.sense, v, &allowed(v)?) && !holds_as_written(row, &result.primal) {
                    return Err(gap(equation));
                }
                Ok(())
            };
            if let Some(source) = Exact::rebuild(&row.expression) {
                let residual = source
                    .value(|j| x.get(j).cloned())
                    .ok_or_else(|| gap("a dropped column survives in the original equation"))?;
                check(&residual, "original equation")?;
            } else {
                let bounds = row
                    .interval(&result.primal)
                    .ok_or_else(|| gap("cannot enclose original row"))?;
                for v in bounds {
                    check(&q(v)?, "original equation")?;
                }
            }
            let generated = row.affine.as_ref().ok_or_else(|| gap("nonlinear term"))?;
            let mut folded = q(generated.constant)?;
            for (&j, &a) in &generated.terms {
                folded += q(a)? * &x[j];
            }
            check(&folded, "generated equation")?;
            if integer {
                continue;
            }
            let y = q(*result.duals.get(i).ok_or_else(|| gap("missing dual"))?)?;
            let signed = if maximize { -&y } else { y.clone() };
            if (row.sense == "l" && signed > tol)
                || (row.sense == "g" && signed < -&tol)
                || (row.sense == "n" && !signed.is_zero())
            {
                return Err(gap("multiplier sign"));
            }
        }
        if integer && result.model_status != 8 {
            let bound = q(result.bound.ok_or_else(|| gap("no integer bound"))?)?;
            if (bound - objective).abs() > tol {
                return Err(gap("open integer gap"));
            }
        }
        Ok(())
    }
}
#[cfg(feature = "native")]
pub(crate) use linear::{changed, holds_as_written, verify_export};

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;
    #[cfg(feature = "native")]
    #[test]
    fn zero_annihilates_only_a_direct_absent_factor() {
        let mut row = [
            Column(0),
            Function("sqr"),
            Number(0.),
            Absent(8),
            Binary(Op::Mul),
            Binary(Op::Add),
        ];
        remove_additive_cancellations(&mut row);
        assert_eq!(row[3], Number(0.));
        let mut unsafe_domain = [Absent(8), Function("log"), Number(0.), Binary(Op::Mul)];
        remove_additive_cancellations(&mut unsafe_domain);
        assert_eq!(unsafe_domain[0], Absent(8));
        let mut rounded = [
            Number(1e20),
            Number(1.),
            Binary(Op::Add),
            Number(1e20),
            Binary(Op::Sub),
            Absent(1),
            Binary(Op::Mul),
        ];
        remove_additive_cancellations(&mut rounded);
        assert_eq!(rounded[5], Absent(1));
    }
    #[test]
    fn box_extrema_keep_repeated_terms_and_infinite_endpoints() {
        use Step::*;
        let ops = [Column(0), Column(0), Binary(Op::Sub)];
        assert_eq!(affine_box(&ops, &[[-2., 3.]]), Some([-5., 5.]));
        assert_eq!(
            affine_box(&[Column(0), Neg], &[[1., f64::INFINITY]]),
            Some([f64::NEG_INFINITY, -1.])
        );
        assert_eq!(affine_box(&[Absent(0)], &[]), None);
    }
    #[test]
    fn elimination_keeps_independent_unknowns_and_nonlinear_operands() {
        use Step::*;
        let mut mixed = [Absent(0), Absent(1), Binary(Op::Sub), Function("sqr")];
        remove_additive_cancellations(&mut mixed);
        assert!(matches!(mixed[0], Absent(_)));
        let mut square = [Absent(0), Function("sqr"), Absent(0), Binary(Op::Sub)];
        remove_additive_cancellations(&mut square);
        assert!(matches!(square[0], Absent(_)));
    }
    #[test]
    fn elimination_counts_exact_multiples() {
        let (mul, sub) = (Binary(Op::Mul), Binary(Op::Sub));
        let row = |rate: f64, w: f64| {
            let mut row = [Number(rate), Absent(0), mul, Number(w), Absent(0), mul, sub];
            remove_additive_cancellations(&mut row);
            row[1] == Number(0.)
        };
        assert!(row(1., 1.) && row(0.3, 0.3));
        // Rounding must not hide a coefficient.
        assert!(!row(0.1 + 0.2, 0.3) && !row(1., 1. + f64::EPSILON));
        let mut half = [
            Absent(0),
            Number(4.),
            Binary(Op::Div),
            Number(0.25),
            Absent(0),
            mul,
            sub,
        ];
        remove_additive_cancellations(&mut half);
        assert_eq!(half[0], Number(0.));
        // A factor that is a column says nothing, nor does a square.
        for (first, second) in [(Column(0), Column(0)), (Absent(0), Absent(0))] {
            let mut row = [first, Absent(0), mul, second, Absent(0), mul, sub];
            remove_additive_cancellations(&mut row);
            assert_eq!(row[1], Absent(0));
        }
    }
    #[test]
    fn a_factor_that_is_zero_through_a_function_removes_a_column() {
        let gone = |factor: &[Step]| {
            let mut row = factor.to_vec();
            row.extend([Absent(0), Binary(Op::Mul)]);
            remove_additive_cancellations(&mut row);
            row[factor.len()] == Number(0.)
        };
        for name in ["sqr", "abs", "sign", "sqrt", "sin", "tanh"] {
            assert!(gone(&[Number(0.), Function(name)]), "{name}");
        }
        assert!(gone(&[Number(1.), Function("log")]));
        assert!(gone(&[Number(0.), Number(3.), Extremum(true)]));
        assert!(gone(&[Number(0.), Number(-3.), Extremum(false)]));
        assert!(!gone(&[Number(0.), Number(3.), Extremum(false)]));
        assert!(gone(&[Number(0.), Number(1.5), Binary(Op::SignPow)]));
        assert!(!gone(&[Number(1.5), Number(0.), Binary(Op::SignPow)]));
        // Rounded to 0, but not 0.
        assert!(!gone(&[Number(1e-200), Function("sqr")]));
        assert!(!gone(&[Number(std::f64::consts::PI), Function("sin")]));
        // Not known, or without a value.
        assert!(!gone(&[Column(0), Function("abs")]));
        assert!(!gone(&[Number(0.), Function("log")]));
        assert!(!gone(&[Number(0.), Function("cos")]));
    }
    #[cfg(feature = "native")]
    #[test]
    fn search_slopes_use_the_midpoint_of_adjacent_doubles() {
        let ops = [
            Number(1.),
            Number(3.),
            Binary(Op::Div),
            Number(1e-12),
            Binary(Op::Div),
            Column(0),
            Binary(Op::Mul),
        ];
        let g = slopes(&ops).unwrap();
        assert_eq!(g, vec![(0, 333333333333.3334)]);
    }

    #[test]
    fn exact_before_collection() {
        let ops = [
            Number(1e16),
            Number(1.0),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
        ];
        assert_eq!(
            crate::algebra::collect(&ops, 1).unwrap().unwrap().constant,
            0.0
        );
        let mut d = Decisions::default();
        assert!(d.eliminated(&ops, &[], "e", 1, "e").is_err());
        assert!(d.eliminated(&ops, &[], "g", 1, "e").is_ok());
    }
    #[test]
    fn absent_columns_are_distinct() {
        let same = [Absent(0), Absent(0), Binary(Op::Sub)];
        assert!(Exact::rebuild(&same).unwrap().constant());
        let other = [Absent(0), Absent(1), Binary(Op::Sub)];
        assert!(!Exact::rebuild(&other).unwrap().constant());
    }
}
