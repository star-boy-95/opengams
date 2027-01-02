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
/// The library functions are not. Common ones stay below one unit. Slopes
/// decide how far a row may miss, and keep these bounds: with wider ones a
/// solution at the very edge of its tolerance loses its verdict.
fn library([lo, hi]: Pair) -> Option<Pair> {
    let error = 4. * f64::EPSILON;
    outward([lo - error * lo.abs(), hi + error * hi.abs()])
}
/// Increasing or decreasing in each argument for a positive base.
fn library_pow(a: Pair, b: Pair) -> Option<Pair> {
    (a[0] > 0.).then_some(())?;
    library(corners(a, b, f64::powf)?)
}
fn library_log(a: Pair) -> Option<Pair> {
    (a[0] > 0.).then_some(())?;
    library([a[0].ln(), a[1].ln()])
}
const fn pair(lo: u64, hi: u64) -> Pair {
    [f64::from_bits(lo), f64::from_bits(hi)]
}
/// Exact Cody-Waite split of `ln(2)`:
/// `LN2_HI` has 21 trailing zero significand bits, so `k * LN2_HI` is exact in
/// binary64 for every integer `|k| <= 2048`. `LN2_LO` brackets `ln(2) - LN2_HI`
/// to 1 ULP, verified against 448-bit MPFR in tests.
const LN2_HI: f64 = f64::from_bits(0x3fe6_2e42_fee0_0000);
const LN2_LO: Pair = pair(0x3dea_39ef_3579_3c76, 0x3dea_39ef_3579_3c77);
/// 1-ULP outward brackets for `1 / (2n + 1)` (`n = 1..=7`) for `ln` Taylor series.
const INV_ODD: [Pair; 7] = [
    pair(0x3fd5_5555_5555_5555, 0x3fd5_5555_5555_5556), // 1/3
    pair(0x3fc9_9999_9999_9999, 0x3fc9_9999_9999_999a), // 1/5
    pair(0x3fc2_4924_9249_2492, 0x3fc2_4924_9249_2493), // 1/7
    pair(0x3fbc_71c7_1c71_c71c, 0x3fbc_71c7_1c71_c71d), // 1/9
    pair(0x3fb7_45d1_745d_1745, 0x3fb7_45d1_745d_1746), // 1/11
    pair(0x3fb3_b13b_13b1_3b13, 0x3fb3_b13b_13b1_3b14), // 1/13
    pair(0x3fb1_1111_1111_1111, 0x3fb1_1111_1111_1112), // 1/15
];
/// 1-ULP outward brackets for `1 / n!` (`n = 1..=12`) for `exp` Taylor series.
const INV_FACT: [Pair; 12] = [
    [1.0, 1.0],
    [0.5, 0.5],
    pair(0x3fc5_5555_5555_5555, 0x3fc5_5555_5555_5556), // 1/3!
    pair(0x3fa5_5555_5555_5555, 0x3fa5_5555_5555_5556), // 1/4!
    pair(0x3f81_1111_1111_1111, 0x3f81_1111_1111_1112), // 1/5!
    pair(0x3f56_c16c_16c1_6c16, 0x3f56_c16c_16c1_6c17), // 1/6!
    pair(0x3f2a_01a0_1a01_a01a, 0x3f2a_01a0_1a01_a01b), // 1/7!
    pair(0x3efa_01a0_1a01_a01a, 0x3efa_01a0_1a01_a01b), // 1/8!
    pair(0x3ec7_1de3_a556_c733, 0x3ec7_1de3_a556_c734), // 1/9!
    pair(0x3e92_7e4f_b778_9f5c, 0x3e92_7e4f_b778_9f5d), // 1/10!
    pair(0x3e5a_e645_67f5_44e3, 0x3e5a_e645_67f5_44e4), // 1/11!
    pair(0x3e21_eed8_eff8_d897, 0x3e21_eed8_eff8_d898), // 1/12!
];
/// Exact power-of-two scaling `v * 2^k` for normal finite positive `v`.
/// Returns `None` if the scaled value would overflow or become subnormal.
fn scale_pow2(v: f64, k: i32) -> Option<f64> {
    if !v.is_normal() || v <= 0.0 {
        return None;
    }
    let bits = v.to_bits();
    let exp = ((bits >> 52) & 0x7ff) as i32;
    let new_exp = exp.checked_add(k)?;
    if !(1..=2046).contains(&new_exp) {
        return None;
    }
    Some(f64::from_bits(
        (bits & !(0x7ff_u64 << 52)) | ((new_exp as u64) << 52),
    ))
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
/// Pure IEEE-754 mathematically proved outward enclosure of `ln(x)` for `x > 0`.
/// Uses exact exponent/mantissa extraction (`x = 2^k * m`, `m ∈ [1/√2, √2]`),
/// outward `t = (m - 1) / (m + 1)` (`|t| <= 0.1716`), degree-15 Horner evaluation
/// of `2 * sum_{n=0}^{7} t^{2n+1} / (2n+1)`, and the proved analytical tail bound
/// `|R| <= 2 * |t|^17 / (17 * (1 - t^2)) < 0.125 * |t|^17`.
fn ln_point(x: f64) -> Option<Pair> {
    if !x.is_finite() || x <= 0.0 {
        return None;
    }
    if x == 1.0 {
        return Some(ZERO);
    }
    let (mut k, mut bits) = if x.is_subnormal() {
        let scaled = x * f64::from_bits((1023_u64 + 54) << 52);
        (-54_i32, scaled.to_bits())
    } else {
        (0_i32, x.to_bits())
    };
    let exp = ((bits >> 52) & 0x7ff) as i32;
    k += exp - 1023;
    bits = (bits & 0x000f_ffff_ffff_ffff) | (1023_u64 << 52);
    let mut m = f64::from_bits(bits);
    if m > std::f64::consts::SQRT_2 {
        m *= 0.5;
        k += 1;
    }
    let mut total = if m == 1.0 {
        ZERO
    } else {
        let num = add([m, m], [-1.0, -1.0])?;
        let den = add([m, m], [1.0, 1.0])?;
        let t = div(num, den)?;
        let t_abs = t[0].abs().max(t[1].abs());
        if t_abs > 0.172 {
            return None;
        }
        let t2 = mul(t, t)?;
        let mut poly = INV_ODD[6];
        for &c in INV_ODD[..6].iter().rev() {
            poly = add(c, mul(t2, poly)?)?;
        }
        poly = add([1.0, 1.0], mul(t2, poly)?)?;
        let base = mul(mul([2.0, 2.0], t)?, poly)?;
        let t2_hi = t2[1];
        let t4 = (t2_hi * t2_hi).next_up();
        let t8 = (t4 * t4).next_up();
        let t16 = (t8 * t8).next_up();
        let rem = ((t16 * t_abs).next_up() * 0.125).next_up();
        if !rem.is_finite() {
            return None;
        }
        add(base, [-rem, rem])?
    };
    if k != 0 {
        let kf = f64::from(k);
        // |k| <= 1074 <= 2048 so `kf * LN2_HI` is bit-exact in binary64.
        let k_hi = kf * LN2_HI;
        let k_lo = mul([kf, kf], LN2_LO)?;
        let k_ln2 = add([k_hi, k_hi], k_lo)?;
        total = add(total, k_ln2)?;
    }
    Some(total)
}

/// Pure IEEE-754 mathematically proved outward enclosure of `exp(y)` for `|y| <= 700`.
/// Reduces `y = k * ln(2) + r` (`|r| <= 0.36`) with exact Cody-Waite `LN2_HI + LN2_LO`,
/// evaluates degree-12 Taylor polynomial via outward Horner, adds the proved Lagrange
/// remainder bound `e^{0.36} * 0.36^{13} / 13! < 5e-16`, and scales by exact `2^k`.
fn exp_point(y: f64) -> Option<Pair> {
    if !y.is_finite() || y.abs() > 700.0 {
        return None;
    }
    if y == 0.0 {
        return Some([1.0, 1.0]);
    }
    let k = (y / std::f64::consts::LN_2).round() as i32;
    let kf = f64::from(k);
    let k_hi = kf * LN2_HI;
    let r0 = add([y, y], [-k_hi, -k_hi])?;
    let k_lo = mul([kf, kf], LN2_LO)?;
    let r = add(r0, neg(k_lo))?;
    if r[0].abs().max(r[1].abs()) > 0.36 {
        return None;
    }
    let mut poly = INV_FACT[11];
    for &c in INV_FACT[..11].iter().rev() {
        poly = add(c, mul(r, poly)?)?;
    }
    poly = add([1.0, 1.0], mul(r, poly)?)?;
    const EXP_REM: f64 = 5.0e-16;
    let [lo, hi] = add(poly, [-EXP_REM, EXP_REM])?;
    if lo <= 0.0 || !hi.is_finite() {
        return None;
    }
    if k == 0 {
        Some([lo, hi])
    } else {
        Some([scale_pow2(lo, k)?, scale_pow2(hi, k)?])
    }
}

fn log(a: Pair) -> Option<Pair> {
    (a[0] > 0.).then_some(())?;
    if a[0] == a[1] {
        ln_point(a[0])
    } else {
        Some([ln_point(a[0])?[0], ln_point(a[1])?[1]])
    }
}

fn exp(a: Pair) -> Option<Pair> {
    if a[0] == a[1] {
        exp_point(a[0])
    } else {
        Some([exp_point(a[0])?[0], exp_point(a[1])?[1]])
    }
}

/// Pure IEEE-754 mathematically proved outward enclosure of `a^b` for `a[0] > 0`.
fn pow(a: Pair, b: Pair) -> Option<Pair> {
    (a[0] > 0.).then_some(())?;
    if b[0] == b[1] {
        let e = b[0];
        if e == 0.0 {
            return Some([1.0, 1.0]);
        }
        if e == 1.0 {
            return Some(a);
        }
        if e == -1.0 {
            return div([1.0, 1.0], a);
        }
        if e == 2.0 {
            return mul(a, a);
        }
        if e == -2.0 {
            return div([1.0, 1.0], mul(a, a)?);
        }
        if e == 0.5 {
            return outward(a.map(f64::sqrt));
        }
        if e == -0.5 {
            return div([1.0, 1.0], outward(a.map(f64::sqrt))?);
        }
    }
    let ln_a = log(a)?;
    let prod = mul(b, ln_a)?;
    exp(prod)
}

struct Node {
    step: Step,
    value: Pair,
    args: [usize; 2],
    column: bool,
}

#[derive(Default)]
struct Scratch {
    nodes: Vec<Node>,
    stack: Vec<usize>,
    slope: Vec<Pair>,
    raw_grad: Vec<(usize, Pair)>,
    final_grad: Vec<(usize, f64)>,
}

thread_local! {
    static SCRATCH: std::cell::RefCell<Scratch> = std::cell::RefCell::new(Scratch::default());
    static VAL_STACK: std::cell::RefCell<Vec<Pair>> = const { std::cell::RefCell::new(Vec::new()) };
}

/// Evaluate only the sound outward value enclosure `[lo, hi]` with zero gradient work.
pub(super) fn value_only(ops: &[Step], x: &[f64]) -> Option<Pair> {
    VAL_STACK.with(|cell| {
        let mut stack = cell.borrow_mut();
        stack.clear();
        for &step in ops {
            let value = match step {
                Step::Number(v) => finite([v, v])?,
                Step::Column(j) => finite([*x.get(j)?; 2])?,
                Step::Neg => {
                    let a = stack.pop()?;
                    neg(a)
                }
                Step::Binary(op) => {
                    let b = stack.pop()?;
                    let a = stack.pop()?;
                    match op {
                        Op::Add => add(a, b)?,
                        Op::Sub => add(a, neg(b))?,
                        Op::Mul => mul(a, b)?,
                        Op::Div => div(a, b)?,
                        Op::Pow => pow(a, b)?,
                        _ => return None,
                    }
                }
                Step::Function("sqr") => {
                    let a = stack.pop()?;
                    mul(a, a)?
                }
                Step::Function("sqrt") => {
                    let a = stack.pop()?;
                    if a[0] <= 0. {
                        return None;
                    }
                    outward(a.map(f64::sqrt))?
                }
                Step::Function("abs") => {
                    let a = stack.pop()?;
                    abs(a)
                }
                Step::Extremum(minimum) => {
                    let b = stack.pop()?;
                    let a = stack.pop()?;
                    extremum(minimum, a, b)
                }
                Step::Function("exp") => {
                    let a = stack.pop()?;
                    exp(a)?
                }
                Step::Function("log") => {
                    let a = stack.pop()?;
                    log(a)?
                }
                _ => return None,
            };
            stack.push(value);
        }
        (stack.len() == 1).then(|| stack[0])
    })
}

/// Both enclosures of a row, for the tests.
#[cfg(test)]
pub(super) fn algebraic(ops: &[Step], x: &[f64]) -> Option<(Pair, BTreeMap<usize, f64>)> {
    Some((value_only(ops, x)?, slopes(ops, x)?))
}

/// The slope of every column in the row, or None if one is uncertain.
pub(super) fn slopes(ops: &[Step], x: &[f64]) -> Option<BTreeMap<usize, f64>> {
    SCRATCH.with(|cell| {
        let mut s = cell.borrow_mut();
        slopes_into(&mut s, ops, x)?;
        Some(s.final_grad.iter().copied().collect())
    })
}

fn slopes_into(s: &mut Scratch, ops: &[Step], x: &[f64]) -> Option<()> {
    s.nodes.clear();
    s.stack.clear();
    for &step in ops {
        let mut args = [usize::MAX; 2];
        let arity = step.arity();
        if arity > 2 {
            return None;
        }
        for i in (0..arity).rev() {
            args[i] = s.stack.pop()?;
        }
        let of = |i: usize| s.nodes[args[i]].value;
        let value = match step {
            Step::Number(v) => finite([v, v])?,
            Step::Column(j) => finite([*x.get(j)?; 2])?,
            Step::Neg => neg(of(0)),
            Step::Binary(Op::Add) => add(of(0), of(1))?,
            Step::Binary(Op::Sub) => add(of(0), neg(of(1)))?,
            Step::Binary(Op::Mul) => mul(of(0), of(1))?,
            Step::Binary(Op::Div) => div(of(0), of(1))?,
            Step::Binary(Op::Pow) => library_pow(of(0), of(1))?,
            Step::Function("sqr") => mul(of(0), of(0))?,
            Step::Function("sqrt") if of(0)[0] > 0. => outward(of(0).map(f64::sqrt))?,
            Step::Function("abs") => abs(of(0)),
            Step::Extremum(minimum) => extremum(minimum, of(0), of(1)),
            Step::Function("exp") => library(of(0).map(f64::exp))?,
            Step::Function("log") => library_log(of(0))?,
            _ => return None,
        };
        let column =
            matches!(step, Step::Column(_)) || args[..arity].iter().any(|&i| s.nodes[i].column);
        s.stack.push(s.nodes.len());
        s.nodes.push(Node {
            step,
            value,
            args,
            column,
        });
    }
    if s.stack.len() != 1 {
        return None;
    }
    // Each value has one use, so its slope is complete when it is reached.
    s.slope.clear();
    s.slope.resize(s.nodes.len(), ZERO);
    *s.slope.last_mut()? = [1., 1.];
    s.raw_grad.clear();
    for k in (0..s.nodes.len()).rev() {
        let node = &s.nodes[k];
        if !node.column {
            continue;
        }
        let g = s.slope[k];
        if let Step::Column(j) = node.step {
            s.raw_grad.push((j, g));
            continue;
        }
        let step = node.step;
        let node_args = node.args;
        let node_value = node.value;
        for i in 0..step.arity() {
            let to = node_args[i];
            if !s.nodes[to].column {
                continue;
            }
            let of = |idx: usize| s.nodes[node_args[idx]].value;
            s.slope[to] = match step {
                Step::Binary(Op::Add) => g,
                Step::Binary(Op::Sub) if i == 0 => g,
                Step::Neg | Step::Binary(Op::Sub) => neg(g),
                Step::Binary(Op::Mul) => mul(g, of(1 - i))?,
                Step::Binary(Op::Div) if i == 0 => div(g, of(1))?,
                Step::Binary(Op::Div) => mul(g, div(div(neg(of(0)), of(1))?, of(1))?)?,
                Step::Binary(Op::Pow) if i == 0 => {
                    let less = add(of(1), [-1., -1.])?;
                    mul(g, mul(of(1), library_pow(of(0), less)?)?)?
                }
                Step::Binary(Op::Pow) => mul(g, mul(node_value, library_log(of(0))?)?)?,
                Step::Function("sqr") => mul(g, mul(of(0), [2., 2.])?)?,
                Step::Function("sqrt") => div(g, mul(node_value, [2., 2.])?)?,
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
                Step::Function("exp") => mul(g, node_value)?,
                Step::Function("log") => div(g, of(0))?,
                _ => return None,
            };
        }
    }
    // Stable, so that the slopes of a column add up in the order found.
    s.raw_grad.sort_by_key(|&(j, _)| j);
    s.final_grad.clear();
    let mut at = 0;
    while let Some(&(j, mut sum)) = s.raw_grad.get(at) {
        at += 1;
        while let Some(&(_, g)) = s.raw_grad.get(at).filter(|(k, _)| *k == j) {
            sum = add(sum, g)?;
            at += 1;
        }
        let [lo, hi] = sum;
        let least = if lo > 0. {
            lo
        } else if hi < 0. {
            hi
        } else if lo == hi {
            0.
        } else {
            return None;
        };
        if least != 0. && hi - lo > WIDTH * least.abs() {
            return None;
        }
        s.final_grad.push((j, least));
    }
    Some(())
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
    fn the_slopes_of_a_repeated_column_add_up() {
        // x + y + 4*x + 2*y + x
        let mut row = vec![Column(1), Column(0), Binary(Op::Add)];
        for (c, j) in [(4., 1), (2., 0), (1., 1)] {
            row.extend([Number(c), Column(j), Binary(Op::Mul), Binary(Op::Add)]);
        }
        let g = slopes(&row, &[3., 5.]).unwrap();
        assert_eq!(g.len(), 2);
        assert!((g[&0] - 3.).abs() < 1e-12 && (g[&1] - 6.).abs() < 1e-12);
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

        // Proved outward pow/exp/log enclose cleanly, while unsupported ops,
        // non-positive bases/logs, overflow, and Step::Absent defer to MPFR.
        let ([lo, hi], g) = algebraic(&[Column(0), Number(2.5), Binary(Op::Pow)], &[2.]).unwrap();
        let exact = 2.0_f64.powf(2.5);
        assert!(lo <= exact && exact <= hi && hi - lo < 1e-12 * exact);
        assert!((g[&0] - 2.5 * 2.0_f64.powf(1.5)).abs() < 1e-12);
        let ([lo, hi], g) = algebraic(&[Column(0), Function("exp")], &[1.]).unwrap();
        let e = std::f64::consts::E;
        assert!(lo <= e && e <= hi && hi - lo < 1e-13 * e);
        assert!((g[&0] - e).abs() < 1e-12);
        assert!(algebraic(&[Column(0), Number(2.5), Binary(Op::Pow)], &[0.]).is_none());
        assert!(algebraic(&[Column(0), Number(2.5), Binary(Op::Pow)], &[-2.]).is_none());
        assert!(algebraic(&[Column(0), Function("log")], &[0.]).is_none());
        assert!(algebraic(&[Column(0), Function("exp")], &[705.]).is_none());
        assert!(algebraic(&[Column(0), Function("sin")], &[1.]).is_none());
        assert!(algebraic(&[Step::Absent(0)], &[1.]).is_none());
    }

    #[test]
    fn pure_ieee_outward_ln_exp_pow_enclose_448bit_mpfr() {
        if !opengams_native::precise::available() {
            return;
        }
        use crate::tape::enclosure::original;

        // Verify ln(x) across subnormals, tiny, near-1, sqrt(2) boundary, and huge values.
        let ln_samples = [
            f64::from_bits(1),
            1e-310,
            1e-300,
            1e-100,
            1e-12,
            0.5,
            std::f64::consts::FRAC_1_SQRT_2.next_down(),
            std::f64::consts::FRAC_1_SQRT_2,
            0.999_999_999_999,
            1.0,
            1.000_000_000_001,
            std::f64::consts::SQRT_2,
            std::f64::consts::SQRT_2.next_up(),
            2.0,
            std::f64::consts::E,
            1e10,
            1e100,
            1e300,
            f64::MAX,
        ];
        for x in ln_samples {
            let [lo, hi] = ln_point(x).unwrap_or_else(|| panic!("ln_point failed for {x:e}"));
            let [mlo, mhi] = original(&[Column(0), Function("log")], &[x]).unwrap();
            assert!(
                lo <= mlo && mhi <= hi,
                "ln({x:e}): [{lo:e}, {hi:e}] failed to enclose MPFR [{mlo:e}, {mhi:e}]"
            );
        }

        // Verify exp(y) across negative, zero, near-k*ln2 boundaries, and large exponents.
        let exp_samples = [
            -700.0,
            -500.0,
            -100.0,
            -10.0,
            -1.0,
            -0.35,
            -0.346_573_590_279_972_6,
            -1e-12,
            0.0,
            1e-12,
            0.346_573_590_279_972_6,
            0.35,
            1.0,
            10.0,
            100.0,
            500.0,
            700.0,
        ];
        for y in exp_samples {
            let [lo, hi] = exp_point(y).unwrap_or_else(|| panic!("exp_point failed for {y:e}"));
            let [mlo, mhi] = original(&[Column(0), Function("exp")], &[y]).unwrap();
            assert!(
                lo <= mlo && mhi <= hi,
                "exp({y:e}): [{lo:e}, {hi:e}] failed to enclose MPFR [{mlo:e}, {mhi:e}]"
            );
        }

        // Verify pow(a, b) on CES / Cobb-Douglas fractional, negative, and integer exponents.
        let bases = [1e-8, 0.01, 0.5, 0.999, 1.0, 1.001, 2.5, 100.0, 1e6];
        let exps = [
            -3.7,
            -2.0,
            -1.5,
            -1.0,
            -0.5,
            -0.333_333_333_333_333_3,
            0.0,
            0.15,
            0.5,
            0.666_666_666_666_666_6,
            1.0,
            1.25,
            2.0,
            3.5,
        ];
        for a in bases {
            for b in exps {
                let row = [Column(0), Number(b), Binary(Op::Pow)];
                if let Some(([lo, hi], _)) = algebraic(&row, &[a]) {
                    let [mlo, mhi] = original(&row, &[a]).unwrap();
                    assert!(
                        lo <= mlo && mhi <= hi,
                        "pow({a:e}, {b:e}): [{lo:e}, {hi:e}] failed to enclose MPFR [{mlo:e}, {mhi:e}]"
                    );
                }
            }
        }
    }
}
