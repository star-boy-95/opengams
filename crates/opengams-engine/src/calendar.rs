//! Calendar functions of serial day numbers. Day 1 is 1 January 1900 and the
//! fraction of a number is the time of the day.
use crate::error::{Diagnostic, Result};

/// Serial number of 1 January 1970.
#[cfg(all(
    feature = "native",
    any(not(target_family = "wasm"), target_os = "wasi")
))]
pub(crate) const EPOCH: f64 = 25568.;
/// 31 December 9999, after which a year has more than four digits.
const LAST: f64 = 2958464.;
const DAY: i64 = 86_400_000;

/// How many arguments a calendar function takes.
pub(crate) fn arguments(name: &str) -> Option<usize> {
    match name {
        "gyear" | "gmonth" | "gday" | "ghour" | "gminute" | "gsecond" | "gmillisec" | "gleap" => {
            Some(1)
        }
        "jdate" | "jtime" => Some(3),
        _ => None,
    }
}

fn leap(year: i64) -> bool {
    year % 4 == 0 && (year % 100 != 0 || year % 400 == 0)
}
fn days(year: i64, month: i64) -> i64 {
    match month {
        2 if leap(year) => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}
/// Days from 1 January 1900 to 1 January of a year.
fn before(year: i64) -> i64 {
    let y = year - 1;
    365 * (year - 1900) + y / 4 - y / 100 + y / 400 - 460
}
fn date(serial: i64) -> [i64; 3] {
    let day = serial - 1;
    let mut year = 1900 + day / 366;
    while before(year + 1) <= day {
        year += 1;
    }
    let mut rest = day - before(year);
    let mut month = 1;
    while rest >= days(year, month) {
        rest -= days(year, month);
        month += 1;
    }
    [year, month, rest + 1]
}

/// The arguments are numbers, neither NA nor UNDF.
pub(crate) fn evaluate(name: &str, args: &[f64], line: usize) -> Result<f64> {
    let error = |s: String| Err(Diagnostic::eval(line, format!("{name}(): {s}")));
    if let &[a, b, c] = args {
        if args.iter().any(|x| x.fract() != 0. || !x.is_finite()) {
            return error("the arguments must be whole numbers".into());
        }
        if name == "jtime" {
            if !(0. ..24.).contains(&a) || !(0. ..60.).contains(&b) || !(0. ..60.).contains(&c) {
                return error(format!(
                    "{a}:{b}:{c} is no time of the day. Hours go from 0 to 23, minutes and seconds from 0 to 59"
                ));
            }
            return Ok((a * 3600. + b * 60. + c) / 86400.);
        }
        if !(1900. ..=9999.).contains(&a) {
            return error(format!("year {a} is not between 1900 and 9999"));
        }
        let (y, m, d) = (a as i64, b as i64, c as i64);
        if !(1..=12).contains(&m) || !(1..=days(y, m)).contains(&d) {
            return error(format!(
                "year {y} has no day {d} in month {m}. For a later day, add days to the serial number"
            ));
        }
        return Ok((before(y) + (1..m).map(|m| days(y, m)).sum::<i64>() + d) as f64);
    }
    let x = args[0];
    if !(1. ..LAST + 1.).contains(&x) {
        return error(format!(
            "serial day {x} is not between 1, the first of January 1900, and {LAST}, the last day of 9999"
        ));
    }
    // "Their integer part contains a unique number for each day", so no time
    // rounds into the next one. Within the day a sum such as jdate(..) +
    // jtime(..) may be off by the rounding error of the number.
    let error = 2. * f64::EPSILON * x;
    let time = ((x.fract() + error) * DAY as f64).floor() as i64;
    let time = time.min(DAY - 1);
    let [year, month, day] = date(x.trunc() as i64);
    Ok(match name {
        "gyear" => year,
        "gmonth" => month,
        "gday" => day,
        "gleap" => i64::from(leap(year)),
        "ghour" => time / 3_600_000,
        "gminute" => time / 60_000 % 60,
        "gsecond" => time / 1000 % 60,
        _ => time % 1000,
    } as f64)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn at(name: &str, args: &[f64]) -> f64 {
        evaluate(name, args, 1).unwrap()
    }

    #[test]
    fn every_day_has_one_number() {
        let mut serial = 0.;
        for year in 1900..2500 {
            for month in 1..=12 {
                for day in 1..=days(year, month) {
                    serial += 1.;
                    let parts = [year as f64, month as f64, day as f64];
                    assert_eq!(at("jdate", &parts), serial);
                    let got = ["gyear", "gmonth", "gday"].map(|f| at(f, &[serial]));
                    assert_eq!(got, parts);
                }
            }
        }
        assert_eq!(at("jdate", &[1900., 1., 1.]), 1.);
        assert_eq!(at("jdate", &[1970., 1., 1.]), EPOCH);
        assert_eq!(at("jdate", &[9999., 12., 31.]), LAST);
        assert_eq!(at("gyear", &[LAST]), 9999.);
    }

    #[test]
    fn times_survive_the_rounding_of_a_sum() {
        for second in (0..86400).step_by(7) {
            let time = [second / 3600, second / 60 % 60, second % 60].map(f64::from);
            let x = 46000. + at("jtime", &time);
            assert_eq!(["ghour", "gminute", "gsecond"].map(|f| at(f, &[x])), time);
            assert_eq!(at("gmillisec", &[x]), 0.);
        }
        let end = at("jdate", &[2023., 1., 1.]) - 1e-9;
        assert_eq!(["gyear", "ghour"].map(|f| at(f, &[end])), [2022., 23.]);
        assert_eq!(at("gmillisec", &[46000. + 1.9 / DAY as f64]), 1.);
        assert_eq!(at("gleap", &[1.]), 0.);
        assert_eq!(at("gleap", &[at("jdate", &[2000., 6., 1.])]), 1.);
        for (name, args) in [
            ("jdate", &[2023., 2., 29.][..]),
            ("jdate", &[1899., 1., 1.]),
            ("jdate", &[2023., 1.5, 1.]),
            ("jtime", &[24., 0., 0.]),
            ("gyear", &[0.5]),
            ("gyear", &[f64::INFINITY]),
        ] {
            assert!(evaluate(name, args, 1).is_err(), "{name}{args:?}");
        }
    }
}
