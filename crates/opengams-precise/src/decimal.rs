use super::*;
use num_bigint::BigUint;
use num_integer::Integer;

// Exact dyadic -> integer / power of ten, then a single nearest-even
// rounding. No intervening floating-point conversion or double rounding.
fn rounded(v: Real, digits: usize) -> Option<(String, i32)> {
    if v.x.is_zero() {
        return Some(("0".repeat(digits), -(digits as i32)));
    }
    let (words, _, sign, e, _) = v.x.as_raw_parts()?;
    let shift = e - (words.len() * WORD_BIT_SIZE) as i32;
    let mut m = BigUint::from_bytes_le(
        &words
            .iter()
            .flat_map(|w| w.to_le_bytes())
            .collect::<Vec<_>>(),
    );
    if shift < 0 {
        m *= BigUint::from(5u8).pow(shift.unsigned_abs())
    } else {
        m <<= shift as usize
    }
    let len = m.to_str_radix(10).len();
    let mut exp = shift.min(0) + len as i32 - digits as i32;
    let scale = BigUint::from(10u8).pow(len.abs_diff(digits) as u32);
    if len > digits {
        let (mut q, r) = m.div_rem(&scale);
        let twice = r << 1usize;
        if twice > scale || twice == scale && q.is_odd() {
            q += 1u8
        }
        m = q;
    } else {
        m *= scale
    }
    let mut text = m.to_str_radix(10);
    if text.len() > digits {
        text.pop();
        exp += 1
    }
    if sign == Sign::Neg {
        text.insert(0, '-')
    }
    Some((text, exp))
}
pub fn decimal_function(input: &str, op: Unary, digits: usize) -> Option<(String, i32)> {
    if !(2..=128).contains(&digits)
        || input.len() > 2048
        || !matches!(op, Unary::Exp | Unary::Log | Unary::Sqrt)
    {
        return None;
    }
    let (num, e) = input.split_once(['e', 'E']).unwrap_or((input, "0"));
    let e = e.parse::<i32>().ok()?;
    if e.unsigned_abs() > 8192 {
        return None;
    }
    let s = num.strip_prefix(['+', '-']).unwrap_or(num);
    let (a, b) = s.split_once('.').unwrap_or((s, ""));
    let raw = format!("{a}{b}");
    if raw.is_empty() || !raw.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let sig = raw.trim_start_matches('0');
    let vals: Vec<_> = sig.bytes().map(|c| c - b'0').collect();
    let sign = if num.starts_with('-') {
        Sign::Neg
    } else {
        Sign::Pos
    };
    // Radix conversion and all three functions are monotone. Only return
    // digits when every enclosed value rounds to the same decimal.
    let eval = |d: Direction| {
        let v = if vals.is_empty() {
            Real::new(0., 1024)?
        } else {
            Real::checked(
                constants(|c| {
                    F::convert_from_radix(
                        sign,
                        &vals,
                        e + sig.len() as i32 - b.len() as i32,
                        astro_float_num::Radix::Dec,
                        1024,
                        d.mode(),
                        c,
                    )
                })?,
                1024,
            )?
        };
        rounded(v.unary(op, d)?, digits)
    };
    let lo = eval(Down)?;
    (lo == eval(Up)?).then_some(lo)
}
