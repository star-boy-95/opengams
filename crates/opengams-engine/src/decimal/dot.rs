//! Bound the rounding of a short sum of products in binary fixed point.
//! Use it only if both directed decimal endpoints lie strictly between
//! the same two binary64 neighbours. Otherwise use the decimal evaluator.
use super::{Op, Step};
use num_traits::Float;

#[derive(Clone, Copy)]
struct Term {
    units: i128,
    power: i32,
    input: bool,
}

impl Term {
    fn new(v: f64) -> Option<Self> {
        if v == 0. {
            return Some(Self {
                units: 0,
                power: 0,
                input: true,
            });
        }
        let (m, e, sign) = v.integer_decode();
        // Keep even products and their final binary neighbours normal.
        if !(-400..=400).contains(&e) {
            return None;
        }
        let shift = m.trailing_zeros();
        Some(Self {
            units: i128::from(m >> shift) * i128::from(sign),
            power: i32::from(e) + shift as i32,
            input: true,
        })
    }

    fn add(self, b: Self, lost: &mut i32) -> Option<Self> {
        let power = match (self.units, b.units) {
            (0, _) => b.power,
            (_, 0) => self.power,
            _ => self.power.min(b.power),
        };
        // Align the terms with room for the carry and sign. Each right
        // shift loses less than one unit at this power of two. Keep
        // the coarsest such unit even when its term later cancels.
        let order = |a: Self| a.power + a.units.unsigned_abs().ilog2() as i32;
        let power = if self.units != 0 && b.units != 0 {
            power.max(order(self).max(order(b)) - 124)
        } else {
            power
        };
        let mut scaled = |a: Self| {
            if a.units == 0 {
                return 0;
            }
            let shift = a.power - power;
            if shift < 0 {
                *lost = (*lost).max(power);
                a.units >> (-shift).min(127)
            } else {
                a.units << shift
            }
        };
        Some(Self {
            units: scaled(self).checked_add(scaled(b))?,
            power,
            input: false,
        })
    }

    fn neg(self) -> Option<Self> {
        Some(Self {
            units: self.units.checked_neg()?,
            ..self
        })
    }
}

pub(super) fn middle(ops: &[Step], x: &[f64]) -> Option<f64> {
    if ops.len() > 512 {
        return None;
    }
    let mut stack = Vec::<Term>::with_capacity(8);
    let mut highest = i32::MIN;
    let mut lost = i32::MIN;
    for &op in ops {
        let t = match op {
            Step::Number(v) => Term::new(v)?,
            Step::Column(j) => Term::new(*x.get(j)?)?,
            Step::Neg => stack.pop()?.neg()?,
            Step::Binary(op) => {
                let b = stack.pop()?;
                let a = stack.pop()?;
                match op {
                    Op::Add => a.add(b, &mut lost)?,
                    Op::Sub => a.add(b.neg()?, &mut lost)?,
                    // Products of inputs are exact in at most 106 bits.
                    // Never multiply a previous decimal rounding error.
                    Op::Mul if a.input && b.input => Term {
                        units: a.units * b.units,
                        power: a.power + b.power,
                        input: false,
                    },
                    _ => return None,
                }
            }
            _ => return None,
        };
        if !t.input && t.units != 0 {
            highest = highest.max(t.power + t.units.unsigned_abs().ilog2() as i32);
        }
        stack.push(t);
    }
    let &[sum] = stack.as_slice() else {
        return None;
    };
    let mag = sum.units.unsigned_abs();
    // Express all errors in final units. Require every accumulated
    // value below 2^127 and every discarded fraction below one unit.
    // The error from rounding to 40 (or 128) digits is then at most
    // 10^-39 * (2^127 + 3*512) < 1 unit per operation. With at most
    // two shifts per addition this gives a bound of three units per
    // operation. Only sums and differences propagate these errors.
    if mag == 0 || highest >= sum.power + 127 || lost > sum.power {
        return None;
    }
    let stride = 1u128 << mag.ilog2().checked_sub(52)?;
    let tail = mag & (stride - 1);
    // Below 2^120 even 512 roundings contribute less than one unit.
    let guard = if lost != i32::MIN {
        3 * ops.len() as u128
    } else if highest < sum.power + 120 {
        0
    } else {
        ops.len() as u128
    };
    if tail <= guard || stride - tail <= guard {
        return None;
    }
    let scale = f64::from_bits(((sum.power + 1023) as u64) << 52);
    let lower = (mag - tail) as f64 * scale;
    let upper = (mag - tail + stride) as f64 * scale;
    Some((0.5 * lower + 0.5 * upper).copysign(sum.units as f64))
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;

    #[test]
    fn short_dots_agree_with_directed_decimal_even_after_cancellation() {
        let mut ops = vec![Number(0.)];
        for i in 0..12 {
            ops.extend([
                Column(2 * i),
                Column(2 * i + 1),
                Binary(Op::Mul),
                Binary(Op::Add),
            ]);
        }
        ops.extend([Column(24), Binary(Op::Sub)]);
        let mut seed = 41_u64;
        let mut taken = 0;
        for scale in [1., 1e-40, 1e40] {
            for _ in 0..100 {
                let mut x = [0.; 25];
                for v in &mut x[..24] {
                    seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1);
                    *v = seed as i64 as f64 * 1e-18 * scale;
                }
                let sum = x[..24]
                    .as_chunks::<2>()
                    .0
                    .iter()
                    .map(|p| p[0] * p[1])
                    .sum::<f64>();
                for b in [sum, 0., -sum] {
                    x[24] = b;
                    if let Some(mid) = middle(&ops, &x) {
                        let [l, h] = super::super::interval(&ops, &x).unwrap();
                        assert_eq!(mid.to_bits(), (l * 0.5 + h * 0.5).to_bits());
                        taken += 1;
                    }
                }
            }
        }
        assert!(taken > 500, "{taken}");
    }

    #[test]
    fn small_terms_may_be_shifted_away_on_either_side() {
        let ops = [
            Column(0),
            Column(1),
            Binary(Op::Mul),
            Column(2),
            Binary(Op::Add),
        ];
        for tiny in [-1e-90, 1e-90] {
            for factor in [-0.3, 0.3] {
                let x = [0.1, factor, tiny];
                let mid = middle(&ops, &x).unwrap();
                let [l, h] = super::super::interval(&ops, &x).unwrap();
                assert_eq!(mid.to_bits(), (l * 0.5 + h * 0.5).to_bits());
            }
        }
    }

    #[test]
    fn boundaries_overflow_and_products_of_sums_stay_decimal() {
        let sum = [Column(0), Column(1), Binary(Op::Add)];
        for x in [
            [1., -1.],
            [1., 2.],
            [1., f64::EPSILON],
            [1., 1e90],
            [f64::MAX, 1.],
            [f64::NAN, 0.],
        ] {
            assert!(middle(&sum, &x).is_none());
        }
        let ops = [
            Column(0),
            Column(1),
            Binary(Op::Sub),
            Column(2),
            Binary(Op::Mul),
        ];
        assert!(middle(&ops, &[1., 0.1, 0.33]).is_none());
    }
}
