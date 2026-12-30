//! Numeric fields first lose fractional digits to fit the field. Narrow
//! fields then switch to an exponent and ultimately to asterisks.
use crate::arithmetic::{eps, is_na};

fn scientific(v: f64, precision: usize, padded: bool) -> String {
    let raw = format!("{v:.precision$E}");
    let Some((m, e)) = raw.split_once('E') else {
        return raw;
    };
    let power = e.parse::<i32>().unwrap_or_default();
    if padded {
        format!(
            "{}{m}E{power:+03}",
            if v.is_sign_negative() { "" } else { " " }
        )
    } else {
        format!("{m}E{power:+}")
    }
}
fn fitted(v: f64, width: usize, limit: usize, padded: bool) -> String {
    let mut result = String::new();
    for precision in (0..=limit).rev() {
        result = scientific(v, precision, padded);
        if width == 0 || result.len() <= width {
            break;
        }
    }
    result
}
fn shorter(v: f64, width: usize) -> String {
    if v == 0. {
        return "0".into();
    }
    let repr = format!("{v:e}");
    let digits = repr
        .split('e')
        .next()
        .unwrap_or("")
        .bytes()
        .filter(u8::is_ascii_digit)
        .count();
    let mut result = String::new();
    for precision in (0..digits).rev() {
        let raw = format!("{v:.precision$E}");
        let Some((m, e)) = raw.split_once('E') else {
            return raw;
        };
        let m = if m.contains('.') {
            m.trim_end_matches('0').trim_end_matches('.')
        } else {
            m
        };
        let exponent = e.parse::<i32>().unwrap_or(0);
        let scientific = format!("{m}E{exponent:+}");
        let sign = if m.starts_with('-') { "-" } else { "" };
        let digits = m.trim_start_matches('-').replace('.', "");
        let at = exponent + 1;
        let fixed = if at <= 0 {
            format!("{sign}0.{}{digits}", "0".repeat((-at) as usize))
        } else if at as usize >= digits.len() {
            format!("{sign}{digits}{}", "0".repeat(at as usize - digits.len()))
        } else {
            let (before, after) = digits.split_at(at as usize);
            format!("{sign}{before}.{after}")
        };
        result = if fixed.len() <= scientific.len() {
            fixed
        } else {
            scientific
        };
        if width == 0 || result.len() <= width {
            break;
        }
    }
    result
}
fn finite(v: f64, width: usize, decimals: usize, mode: usize) -> String {
    match mode {
        2 => return fitted(v, width, decimals.min(16), true),
        3 => {
            if v.abs() >= 1e17 {
                return fitted(v, width, 16, false);
            }
            if width == 0 {
                let s = format!("{v:?}");
                if let Some((m, e)) = s.split_once('e')
                    && let Ok(n) = e.parse::<i32>()
                {
                    return format!("{m}e{n:+03}");
                }
                return s.strip_suffix(".0").unwrap_or(&s).into();
            }
            let whole = format!("{v:.0}").len();
            if whole > width {
                return fitted(v, width, 16, false);
            }
            let mut digits = width.saturating_sub(whole + 1);
            let mut s = format!("{v:.digits$}");
            if s.len() > width {
                digits = width.saturating_sub(s.find('.').unwrap_or(s.len()) + 1);
                s = format!("{v:.digits$}");
            }
            return s;
        }
        4 => return shorter(v, width),
        _ => {}
    }
    for digits in (0..=decimals).rev() {
        let s = format!("{v:.digits$}");
        if width == 0 || s.len() <= width {
            if v != 0.
                && s.parse::<f64>() == Ok(0.)
                && (mode == 0 || format!("{v:.decimals$}").parse::<f64>() != Ok(0.))
            {
                break;
            }
            return s;
        }
    }
    fitted(
        v,
        width,
        if width == 0 { decimals.min(16) } else { 16 },
        false,
    )
}

pub(super) fn format(
    v: f64,
    width: usize,
    decimals: usize,
    rounding: usize,
    tolerance: f64,
) -> String {
    let result = if eps(v) {
        "EPS".into()
    } else if is_na(v) {
        "NA".into()
    } else if v.is_nan() {
        "UNDF".into()
    } else if v == f64::INFINITY {
        "+INF".into()
    } else if v == f64::NEG_INFINITY {
        "-INF".into()
    } else {
        finite(
            if v.abs() < tolerance { 0. } else { v },
            width,
            decimals,
            rounding,
        )
    };
    if width > 0 && result.len() > width {
        "*".repeat(width)
    } else {
        result
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rounding_width_and_specials() {
        assert_eq!(format(-0., 4, 2, 1, 1e-10), "EPS");
        assert_eq!(format(f64::INFINITY, 3, 2, 1, 0.), "***");
        assert_eq!(format(0.004, 0, 2, 1, 0.), "0.00");
        assert_eq!(format(0.004, 0, 2, 0, 0.), "4.00E-3");
        assert_eq!(format(123.25, 4, 2, 1, 0.), "123");
        assert_eq!(format(123.25, 0, 2, 2, 0.), " 1.23E+02");
        assert_eq!(format(1e-6, 0, 4, 3, 0.), "1e-06");
        assert_eq!(format(0.000123, 0, 0, 4, 0.), "1.23E-4");
        assert_eq!(format(-12.125, 7, 2, 1, 0.), "-12.12");
    }
}
