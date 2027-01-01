//! Slopes of a written row in binary64 with outward rounding. Most rows
//! cancel nothing, and need no higher precision to say so. Leave every
//! other row, and every function without a simple bound here, to MPFR.
use crate::algebra::Step;
use crate::arithmetic::Op;
use std::collections::BTreeMap;

type Pair = [f64; 2];
/// The widest slope, relative to its size, that counts as certain.
const WIDTH: f64 = 1e-9;

fn finite(v: Pair) -> Option<Pair> {
    v.iter().all(|v| v.is_finite()).then_some(v)
}
/// Correctly rounded operations are at most half a unit away.
fn outward([lo, hi]: Pair) -> Option<Pair> {
    finite([lo.next_down(), hi.next_up()])
}
/// The library functions are not. Common ones stay below one unit.
fn library([lo, hi]: Pair) -> Option<Pair> {
    let error = 4. * f64::EPSILON;
    outward([lo - error * lo.abs(), hi + error * hi.abs()])
}
fn corners(a: Pair, b: Pair, f: impl Fn(f64, f64) -> f64) -> Option<Pair> {
    let all = [f(a[0], b[0]), f(a[0], b[1]), f(a[1], b[0]), f(a[1], b[1])];
    // min and max would skip one that is not a number.
    all.iter().all(|v| v.is_finite()).then(|| {
        [
            all.into_iter().fold(f64::INFINITY, f64::min),
            all.into_iter().fold(f64::NEG_INFINITY, f64::max),
        ]
    })
}
const ZERO: Pair = [0., 0.];

fn neg(a: Pair) -> Pair {
    [-a[1], -a[0]]
}
fn abs(a: Pair) -> Pair {
    if a[0] >= 0. {
        a
    } else if a[1] <= 0. {
        neg(a)
    } else {
        [0., (-a[0]).max(a[1])]
    }
}
fn extremum(minimum: bool, a: Pair, b: Pair) -> Pair {
    if minimum {
        [a[0].min(b[0]), a[1].min(b[1])]
    } else {
        [a[0].max(b[0]), a[1].max(b[1])]
    }
}
fn add(a: Pair, b: Pair) -> Option<Pair> {
    if a == ZERO {
        Some(b)
    } else if b == ZERO {
        Some(a)
    } else {
        outward([a[0] + b[0], a[1] + b[1]])
    }
}
fn mul(a: Pair, b: Pair) -> Option<Pair> {
    if a == ZERO || b == ZERO {
        Some(ZERO)
    } else if a == [1., 1.] {
        Some(b)
    } else if b == [1., 1.] {
        Some(a)
    } else if a == [-1., -1.] {
        Some(neg(b))
    } else if b == [-1., -1.] {
        Some(neg(a))
    } else {
        outward(corners(a, b, |a, b| a * b)?)
    }
}
fn div(a: Pair, b: Pair) -> Option<Pair> {
    if b[0] <= 0. && b[1] >= 0. {
        None
    } else if a == ZERO {
        Some(ZERO)
    } else {
        outward(corners(a, b, |a, b| a / b)?)
    }
}
/// Increasing or decreasing in each argument for a positive base.
fn pow(a: Pair, b: Pair) -> Option<Pair> {
    (a[0] > 0.).then_some(())?;
    library(corners(a, b, f64::powf)?)
}
fn log(a: Pair) -> Option<Pair> {
    (a[0] > 0.).then_some(())?;
    library([a[0].ln(), a[1].ln()])
}

struct Node {
    step: Step,
    value: Pair,
    args: [usize; 2],
    column: bool,
}

/// Evaluate an exact IEEE-754 algebraic expression (`+`, `-`, `*`, `/`, `sqr`,
/// `sqrt`, `abs`, `min`, `max`) with outward binary64 rounding, returning both
/// the sound outward value enclosure `[lo, hi]` and certain written slopes.
/// Returns `None` if any transcendental/other operation, domain boundary, or
/// uncertain slope is encountered (caller falls back to 448-bit MPFR).
pub(super) fn algebraic(ops: &[Step], x: &[f64]) -> Option<(Pair, BTreeMap<usize, f64>)> {
    eval_certain(ops, x, false)
}

/// The slope of every column in the row, or None if one is uncertain.
pub(super) fn slopes(ops: &[Step], x: &[f64]) -> Option<BTreeMap<usize, f64>> {
    eval_certain(ops, x, true).map(|(_, g)| g)
}

fn eval_certain(
    ops: &[Step],
    x: &[f64],
    allow_transcendental: bool,
) -> Option<(Pair, BTreeMap<usize, f64>)> {
    let mut nodes: Vec<Node> = Vec::with_capacity(ops.len());
    let mut stack: Vec<usize> = Vec::new();
    for &step in ops {
        let mut args = [usize::MAX; 2];
        let arity = step.arity();
        if arity > 2 {
            return None;
        }
        for i in (0..arity).rev() {
            args[i] = stack.pop()?;
        }
        let of = |i: usize| nodes[args[i]].value;
        let value = match step {
            Step::Number(v) => finite([v, v])?,
            Step::Column(j) => finite([*x.get(j)?; 2])?,
            Step::Neg => neg(of(0)),
            Step::Binary(Op::Add) => add(of(0), of(1))?,
            Step::Binary(Op::Sub) => add(of(0), neg(of(1)))?,
            Step::Binary(Op::Mul) => mul(of(0), of(1))?,
            Step::Binary(Op::Div) => div(of(0), of(1))?,
            Step::Binary(Op::Pow) if allow_transcendental => pow(of(0), of(1))?,
            Step::Function("sqr") => mul(of(0), of(0))?,
            Step::Function("sqrt") if of(0)[0] > 0. => outward(of(0).map(f64::sqrt))?,
            Step::Function("abs") => abs(of(0)),
            Step::Extremum(minimum) => extremum(minimum, of(0), of(1)),
            Step::Function("exp") if allow_transcendental => library(of(0).map(f64::exp))?,
            Step::Function("log") if allow_transcendental => log(of(0))?,
            _ => return None,
        };
        let column =
            matches!(step, Step::Column(_)) || args[..arity].iter().any(|&i| nodes[i].column);
        stack.push(nodes.len());
        nodes.push(Node {
            step,
            value,
            args,
            column,
        });
    }
    if stack.len() != 1 {
        return None;
    }
    let root_value = nodes.last()?.value;
    // Each value has one use, so its slope is complete when it is reached.
    let mut slope = vec![ZERO; nodes.len()];
    *slope.last_mut()? = [1., 1.];
    let mut out: BTreeMap<usize, Pair> = BTreeMap::new();
    for (k, node) in nodes.iter().enumerate().rev() {
        if !node.column {
            continue;
        }
        let g = slope[k];
        if let Step::Column(j) = node.step {
            let old = out.entry(j).or_insert(ZERO);
            *old = add(*old, g)?;
            continue;
        }
        for i in 0..node.step.arity() {
            let to = node.args[i];
            if !nodes[to].column {
                continue;
            }
            let of = |i: usize| nodes[node.args[i]].value;
            slope[to] = match node.step {
                Step::Binary(Op::Add) => g,
                Step::Binary(Op::Sub) if i == 0 => g,
                Step::Neg | Step::Binary(Op::Sub) => neg(g),
                Step::Binary(Op::Mul) => mul(g, of(1 - i))?,
                Step::Binary(Op::Div) if i == 0 => div(g, of(1))?,
                Step::Binary(Op::Div) => mul(g, div(div(neg(of(0)), of(1))?, of(1))?)?,
                Step::Binary(Op::Pow) if i == 0 => {
                    let less = add(of(1), [-1., -1.])?;
                    mul(g, mul(of(1), pow(of(0), less)?)?)?
                }
                Step::Binary(Op::Pow) => mul(g, mul(node.value, log(of(0))?)?)?,
                Step::Function("sqr") => mul(g, mul(of(0), [2., 2.])?)?,
                Step::Function("sqrt") => div(g, mul(node.value, [2., 2.])?)?,
                Step::Function("abs") => {
                    let a = of(0);
                    if a[0] > 0. {
                        g
                    } else if a[1] < 0. {
                        neg(g)
                    } else {
                        return None;
                    }
                }
                Step::Extremum(minimum) => {
                    let (a, b) = (of(0), of(1));
                    let left_wins = if minimum { a[1] < b[0] } else { a[0] > b[1] };
                    let right_wins = if minimum { b[1] < a[0] } else { b[0] > a[1] };
                    if left_wins {
                        if i == 0 { g } else { ZERO }
                    } else if right_wins {
                        if i == 1 { g } else { ZERO }
                    } else {
                        return None;
                    }
                }
                Step::Function("exp") => mul(g, node.value)?,
                Step::Function("log") => div(g, of(0))?,
                _ => return None,
            };
        }
    }
    let grad: BTreeMap<usize, f64> = out
        .into_iter()
        .map(|(j, [lo, hi])| {
            let least = if lo > 0. {
                lo
            } else if hi < 0. {
                hi
            } else {
                return (lo == hi).then_some((j, 0.));
            };
            (hi - lo <= WIDTH * least.abs()).then_some((j, least))
        })
        .collect::<Option<_>>()?;
    Some((root_value, grad))
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::{Binary, Column, Function, Number};
    #[test]
    fn ordinary_rows_are_certain_and_cancelled_ones_are_not() {
        // (0.4 + 0.6*x**0.5)**2 - x*y
        let row = [
            Number(0.4),
            Number(0.6),
            Column(0),
            Number(0.5),
            Binary(Op::Pow),
            Binary(Op::Mul),
            Binary(Op::Add),
            Function("sqr"),
            Column(0),
            Column(1),
            Binary(Op::Mul),
            Binary(Op::Sub),
        ];
        let g = slopes(&row, &[4., 3.]).unwrap();
        // 2*1.6*0.6*0.5/2 - 3
        assert!((g[&0] + 2.52).abs() < 1e-12 && g[&0].abs() < 2.52 && g[&1] == -4.);
        assert_eq!(slopes(&row, &[4., 2.3e-10]).unwrap()[&1], -4.);
        assert!(slopes(&row, &[0., 3.]).is_none());
        // The slope of x*y in x is exactly zero at y = 0.
        let g = slopes(&row[8..11], &[4., 0.]).unwrap();
        assert_eq!((g[&0], g[&1]), (0., 4.));
        // (1e16 + 1 - 1e16)*x
        let lost = [
            Number(1e16),
            Number(1.),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
            Column(0),
            Binary(Op::Mul),
        ];
        assert!(slopes(&lost, &[2.]).is_none());
        // 0.1*x + 0.2*x - 0.3*x
        let mut lost = vec![];
        for (c, op) in [(0.1, None), (0.2, Some(Op::Add)), (0.3, Some(Op::Sub))] {
            lost.extend([Number(c), Column(0), Binary(Op::Mul)]);
            lost.extend(op.map(Binary));
        }
        assert!(slopes(&lost, &[1.]).is_none());
        assert!(slopes(&[Column(0), Function("exp")], &[1e3]).is_none());
        assert!(slopes(&[Number(0.), Column(0), Binary(Op::Div)], &[0.]).is_none());
    }

    #[test]
    fn abs_extremum_and_algebraic_enclosure_are_sound() {
        // abs(x - 1) - y
        let abs_row = [
            Column(0),
            Number(1.),
            Binary(Op::Sub),
            Function("abs"),
            Column(1),
            Binary(Op::Sub),
        ];
        let ([lo, hi], g) = algebraic(&abs_row, &[3., 2.]).unwrap();
        assert!(lo <= 0. && hi >= 0. && g[&0] == 1. && g[&1] == -1.);
        let ([lo, hi], g) = algebraic(&abs_row, &[-2., 3.]).unwrap();
        assert!(lo <= 0. && hi >= 0. && g[&0] == -1. && g[&1] == -1.);
        // At the kink x = 1, both slopes and algebraic must defer to exact MPFR.
        assert!(slopes(&abs_row, &[1., 0.]).is_none());
        assert!(algebraic(&abs_row, &[1., 0.]).is_none());

        // min(x, y) - 2
        let min_row = [
            Column(0),
            Column(1),
            Step::Extremum(true),
            Number(2.),
            Binary(Op::Sub),
        ];
        let ([lo, hi], g) = algebraic(&min_row, &[2., 5.]).unwrap();
        assert!(lo <= 0. && hi >= 0. && g[&0] == 1. && g[&1] == 0.);
        let ([lo, hi], g) = algebraic(&min_row, &[5., 2.]).unwrap();
        assert!(lo <= 0. && hi >= 0. && g[&0] == 0. && g[&1] == 1.);
        assert!(algebraic(&min_row, &[2., 2.]).is_none());

        // Transcendentals and Step::Absent must be rejected by algebraic().
        assert!(algebraic(&[Column(0), Number(2.5), Binary(Op::Pow)], &[2.]).is_none());
        assert!(algebraic(&[Column(0), Function("exp")], &[1.]).is_none());
        assert!(algebraic(&[Step::Absent(0)], &[1.]).is_none());
    }
}
