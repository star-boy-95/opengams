//! GAMS extended-range arithmetic. Only the storage and execution layers
//! interpret the sign of zero and the two distinct NaN payloads.
use crate::error::{Diagnostic, Result, quoted};
use crate::runtime::Runtime;
use crate::source::{Mode, Modes, Source};
use serde_json::{Value, json};
use std::cmp::Ordering;

pub const NA: f64 = f64::from_bits(0x7ff8_0000_0000_07a2);
pub const UNDF: f64 = f64::from_bits(0x7ff8_0000_0000_0000);
pub const EPS: f64 = -0.0;
pub const INF: f64 = f64::INFINITY;

#[cfg(feature = "native")]
/// Compensated sum for dot products, including cancellation in a pivot row.
pub(crate) fn compensated(values: impl Iterator<Item = f64>) -> f64 {
    let (mut high, mut low) = (0f64, 0f64);
    for value in values {
        let next = high + value;
        low += if high.abs() >= value.abs() {
            (high - next) + value
        } else {
            (value - next) + high
        };
        high = next;
    }
    if low != 0. && low.is_finite() {
        high + low
    } else {
        high
    }
}

pub fn eps(x: f64) -> bool {
    x.to_bits() == EPS.to_bits()
}
pub fn is_na(x: f64) -> bool {
    x.to_bits() == NA.to_bits()
}
pub fn truth(x: f64) -> bool {
    x.to_bits() != 0
}
/// The guide calls every special value true. In published results of GAMS
/// "not NA" is true as well, so nobody can say what a program expects. It is
/// an error only where it decides the result, see `join`.
pub fn not(x: f64, line: usize) -> Result<f64> {
    if x.is_nan() {
        let (what, code) = if is_na(x) { ("NA", 5) } else { ("UNDF", 4) };
        return Err(Diagnostic {
            undecided: true,
            ..Diagnostic::eval(
                line,
                format!(
                    "'not' of {what} decides the result here, and it is not certain what GAMS gives. Treat the missing value apart: if(mapVal(x)={code}, r = 1; else r = not x;); or leave it out in the condition of the index: sum(i$(mapVal(x(i))<>{code}), not x(i))"
                ),
            )
        });
    }
    Ok(flag(!truth(x)))
}
/// The result of a logical operator that one side settles alone.
pub(crate) fn settled(op: Op, x: f64, left: bool) -> Option<f64> {
    match (op, truth(x)) {
        (Op::And, false) => Some(0.),
        (Op::Or, true) => Some(1.),
        (Op::Imp, right) if left != right => Some(1.),
        _ => None,
    }
}
/// Both sides of an operator, of which one may be undecided. An error of
/// any other kind counts first.
pub(crate) fn join(op: Op, a: Result<f64>, b: Result<f64>, line: usize) -> Result<f64> {
    match (a, b) {
        (Ok(a), Ok(b)) => binary(op, a, b, line),
        (Err(why), _) | (_, Err(why)) if !why.undecided => Err(why),
        (Ok(x), Err(why)) => settled(op, x, true).ok_or(why),
        (Err(why), Ok(x)) => settled(op, x, false).ok_or(why),
        (Err(why), Err(_)) => Err(why),
    }
}
/// Conditions tested in order up to the first that is false. That one also
/// settles the result after an undecided one, unless a random draw is made
/// on the way: it would be left out if the undecided one were false.
pub(crate) fn every<T>(
    rt: &Runtime<'_>,
    parts: impl IntoIterator<Item = T>,
    mut test: impl FnMut(T) -> Result<bool>,
) -> Result<bool> {
    let mut open: Option<Diagnostic> = None;
    let mut draws = 0;
    for part in parts {
        let found = test(part);
        if let Some(mut why) = open.take_if(|_| rt.draws() != draws) {
            why.undecided = false;
            return Err(why);
        }
        match found {
            Ok(true) => {}
            Ok(false) => return Ok(false),
            Err(why) if open.is_none() && !why.undecided => return Err(why),
            Err(why) => {
                draws = rt.draws();
                open.get_or_insert(why);
            }
        }
    }
    open.map_or(Ok(true), Err)
}
pub fn flag(b: bool) -> f64 {
    f64::from(b)
}
pub fn neg(x: f64) -> f64 {
    if x == 0.0 || x.is_nan() { x } else { -x }
}
pub(crate) fn read_number(value: &Value) -> Option<f64> {
    match value.as_str() {
        Some("NA") => Some(NA),
        Some("UNDF") => Some(UNDF),
        Some("EPS") => Some(EPS),
        Some("INF") => Some(f64::INFINITY),
        Some("-INF") => Some(f64::NEG_INFINITY),
        _ => value.as_f64(),
    }
}
pub fn number(x: f64) -> Value {
    if eps(x) {
        json!("EPS")
    } else if is_na(x) {
        json!("NA")
    } else if x.is_nan() {
        json!("UNDF")
    } else if x == INF {
        json!("INF")
    } else if x == -INF {
        json!("-INF")
    } else {
        json!(x)
    }
}

/// A number of the program. Very small ones get the warning of GAMS.
pub fn constant(text: &str, line: usize, source: &Source, data: bool) -> Result<f64> {
    let modes = source.modes(line);
    let x = literal(text, line, modes, data)?;
    if modes.has(Mode::Digit) && x != 0. && x.abs() <= 1e-275 {
        let what = format!(
            "very small exponent in {} (GAMS warning 595)",
            quoted(text.trim())
        );
        source.warn(Diagnostic::parse(line, 0, what));
    }
    Ok(x)
}

pub fn literal(text: &str, line: usize, modes: Modes, data: bool) -> Result<f64> {
    let s = text.trim().to_ascii_lowercase();
    match s.as_str() {
        "yes" => Ok(1.0),
        "no" => Ok(0.0),
        "inf" | "+inf" => Ok(INF),
        "-inf" => Ok(-INF),
        "eps" => Ok(EPS),
        "na" => Ok(NA),
        "undf" if data && !modes.has(Mode::Undf) => Err(Diagnostic::parse(
            line,
            0,
            "UNDF can only be entered after $onUNDF; use NA for a value that is not available",
        )),
        "undf" => Ok(UNDF),
        _ => {
            let invalid = || {
                let hint = if text.contains(',') {
                    ". Use a decimal point, for example 1.25."
                } else {
                    ""
                };
                format!("Invalid numeric literal {}{hint}", quoted(text))
            };
            let x = s
                .parse::<f64>()
                .ok()
                .filter(|x| {
                    !x.is_nan()
                        && s.as_bytes()
                            .iter()
                            .all(|c| c.is_ascii_digit() || b"+-.e".contains(c))
                })
                .ok_or_else(|| Diagnostic::parse(line, 0, invalid()))?;
            if x.abs() >= 1e300 {
                return if modes.has(Mode::Digit) {
                    Err(Diagnostic::parse(
                        line,
                        0,
                        format!(
                            "{}: too large, numbers must be smaller than 1e300 (GAMS error 106). Write INF, or $offDigit to read it as UNDF",
                            invalid()
                        ),
                    ))
                } else {
                    Ok(UNDF)
                };
            }
            if x.abs() > 1e-285 {
                return Ok(x);
            }
            if s.split('e')
                .next()
                .is_none_or(|t| !t.bytes().any(|b| matches!(b, b'1'..=b'9')))
            {
                return Ok(0.0);
            }
            if modes.has(Mode::Digit) {
                Err(Diagnostic::parse(
                    line,
                    0,
                    format!(
                        "{}: too close to 0 (GAMS error 594). Write 0 or EPS, or $offDigit to read it as EPS",
                        invalid()
                    ),
                ))
            } else {
                Ok(EPS)
            }
        }
    }
}

mod smoothing;
pub use smoothing::Smoothing;

/// Binary data functions which must survive until the written-row
/// check, even though no variable enters either argument.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum DataFunction {
    Remainder,
    RoundDigits,
    Div0,
    CvPower,
    LinearExp,
    QuadraticExp,
}

impl DataFunction {
    pub fn from_call(name: &str, count: usize) -> Option<Self> {
        Some(match (name, count) {
            ("mod", 2) => Self::Remainder,
            ("round", 2) => Self::RoundDigits,
            ("div0", 2) => Self::Div0,
            ("cvpower", 2) => Self::CvPower,
            ("slexp", 1 | 2) => Self::LinearExp,
            ("sqexp", 1 | 2) => Self::QuadraticExp,
            _ => return None,
        })
    }

    pub fn name(self) -> &'static str {
        match self {
            Self::Remainder => "mod",
            Self::RoundDigits => "round",
            Self::Div0 => "div0",
            Self::CvPower => "cvpower",
            Self::LinearExp => "slexp",
            Self::QuadraticExp => "sqexp",
        }
    }

    pub fn discontinuous(self) -> bool {
        matches!(self, Self::Remainder | Self::RoundDigits | Self::Div0)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum Op {
    Add,
    Sub,
    Mul,
    Div,
    Pow,
    SignPow,
    Atan2,
    Binomial,
    Data(DataFunction),
    Smooth(Smoothing),
    Eq,
    Ne,
    Lt,
    Le,
    Gt,
    Ge,
    And,
    Or,
    Imp,
    Eqv,
    Xor,
    When,
    Lead,
    Lag,
}

impl Op {
    pub fn parse(token: &str) -> Option<(Self, u8)> {
        use Op::*;
        Some(match token {
            "or" => (Or, 1),
            "xor" => (Xor, 1),
            "imp" | "->" => (Imp, 1),
            "eqv" | "<=>" => (Eqv, 1),
            "and" => (And, 2),
            "=" | "eq" => (Eq, 4),
            "<>" | "ne" => (Ne, 4),
            "<" | "lt" => (Lt, 4),
            "<=" | "le" => (Le, 4),
            ">" | "gt" => (Gt, 4),
            ">=" | "ge" => (Ge, 4),
            "+" => (Add, 5),
            "-" => (Sub, 5),
            "++" => (Lead, 5),
            "--" => (Lag, 5),
            "*" => (Mul, 6),
            "/" => (Div, 6),
            "**" | "^" => (Pow, 8),
            "$" => (When, 9),
            _ => return None,
        })
    }
    pub fn text(self) -> &'static str {
        use Op::*;
        match self {
            Add => "+",
            Sub => "-",
            Mul => "*",
            Div => "/",
            Pow => "**",
            SignPow => "signpower",
            Atan2 => "arctan2",
            Binomial => "binomial",
            Data(f) => f.name(),
            Smooth(f) => f.name(),
            Eq => "=",
            Ne => "<>",
            Lt => "<",
            Le => "<=",
            Gt => ">",
            Ge => ">=",
            And => "and",
            Or => "or",
            Imp => "imp",
            Eqv => "eqv",
            Xor => "xor",
            When => "$",
            Lead => "++",
            Lag => "--",
        }
    }
}

fn nan(a: f64, b: f64) -> f64 {
    if (a.is_nan() && !is_na(a)) || (b.is_nan() && !is_na(b)) {
        UNDF
    } else {
        NA
    }
}

/// Six significant figures, shared by diagnostic arguments and affine listings.
pub(crate) fn general(x: f64) -> String {
    if !x.is_finite() {
        return x.to_string().to_ascii_lowercase();
    }
    let sci = format!("{x:.5e}");
    let Some((mantissa, e)) = sci.split_once('e') else {
        return sci;
    };
    let e = e.parse::<i32>().unwrap_or_default();
    if !(-4..6).contains(&e) {
        let v = mantissa.trim_end_matches('0').trim_end_matches('.');
        return format!("{v}e{e:+03}");
    }
    let raw = format!("{x:.*}", (5 - e) as usize);
    if raw.contains('.') {
        raw.trim_end_matches('0').trim_end_matches('.').into()
    } else {
        raw
    }
}

pub(crate) fn repr(x: f64) -> String {
    if x.is_nan() {
        return "nan".into();
    }
    let s = format!("{x:?}");
    if let Some((head, exp)) = s.split_once('e')
        && let Ok(n) = exp.parse::<i32>()
    {
        format!("{head}e{n:+03}")
    } else {
        s
    }
}

fn pow(a: f64, b: f64, integer: bool, line: usize) -> Result<f64> {
    let fail = |msg: String| Err(Diagnostic::eval(line, msg));
    if a.is_nan() || b.is_nan() {
        return Ok(nan(a, b));
    }
    if integer && (!b.is_finite() || b.fract() != 0.0) {
        return fail(format!(
            "power({a:?},{b:?}): the exponent must be an integer"
        ));
    }
    if !integer && a < 0.0 {
        return fail(format!(
            "Domain error: negative base ({a:?}) in {a:?} ** {b:?}; use power(x,n) for integer n"
        ));
    }
    if !b.is_finite() && a > 0.0 && a.is_finite() {
        return fail(format!("Undefined power {a:?} ** {b:?}"));
    }
    if b == 0.0 {
        return Ok(1.0);
    }
    if a == 0.0 {
        if b < 0.0 {
            return fail(format!("Division by zero in 0 ** {b:?}"));
        }
        return Ok(if b.is_infinite() { 0.0 } else { a });
    }
    let y = a.powf(b);
    if y.is_infinite() && a.is_finite() {
        return fail(format!("Overflow in {a:?} ** {b:?}"));
    }
    Ok(if y == 0.0 { 0.0 } else { y })
}

pub fn binary(op: Op, a: f64, b: f64, line: usize) -> Result<f64> {
    use Op::*;
    let y = match op {
        Add => a + b,
        Sub => a - b,
        Mul => a * b,
        Div => {
            if b.abs() <= 1e-300 {
                return Err(Diagnostic::eval(
                    line,
                    if eps(b) {
                        "Division by EPS"
                    } else {
                        "Division by zero"
                    },
                ));
            }
            a / b
        }
        Pow => return pow(a, b, false, line),
        SignPow => return call("signpower", &[a, b], line),
        Atan2 => return call("arctan2", &[a, b], line),
        Binomial => return call("binomial", &[a, b], line),
        Data(f) => return call(f.name(), &[a, b], line),
        Smooth(f) => return call(f.name(), &[a, b], line),
        Eq | Ne => {
            let equal = a == b || a.is_nan() && b.is_nan() && is_na(a) == is_na(b);
            return Ok(flag(equal == (op == Eq)));
        }
        Lt | Le | Gt | Ge => {
            let ord = a.partial_cmp(&b).ok_or_else(|| {
                Diagnostic::eval(
                    line,
                    format!("Cannot order NA or UNDF with '{}'. Check mapVal(x) first: it is 5 for NA and 4 for UNDF.", op.text()),
                )
            })?;
            return Ok(flag(match op {
                Lt => ord == Ordering::Less,
                Le => ord != Ordering::Greater,
                Gt => ord == Ordering::Greater,
                _ => ord != Ordering::Less,
            }));
        }
        And => return Ok(flag(truth(a) && truth(b))),
        Or => return Ok(flag(truth(a) || truth(b))),
        Imp => return Ok(flag(!truth(a) || truth(b))),
        Eqv => return Ok(flag(truth(a) == truth(b))),
        Xor => return Ok(flag(truth(a) != truth(b))),
        When => return Ok(if truth(b) { a } else { 0.0 }),
        Lag | Lead => return Err(Diagnostic::gap(line, "circular lag outside a subscript")),
    };
    if y.is_finite() && y != 0.0 {
        return Ok(y);
    }
    if y.is_infinite() {
        if a.is_finite() && b.is_finite() {
            return Err(Diagnostic::eval(
                line,
                format!("Overflow in {} {} {}", repr(a), op.text(), repr(b)),
            ));
        }
        return Ok(y);
    }
    if y.is_nan() {
        if a.is_nan() || b.is_nan() {
            return Ok(nan(a, b));
        }
        return match op {
            Mul => Err(Diagnostic::eval(
                line,
                "Undefined multiplication of zero and infinity",
            )),
            Div => Ok(if a.is_sign_negative() == b.is_sign_negative() {
                1.0
            } else {
                -1.0
            }),
            _ => Ok(0.0),
        };
    }
    let keep = match op {
        Add | Sub => a == 0.0 && (eps(a) || eps(b)),
        Mul => (eps(a) && truth(b)) || (eps(b) && truth(a)),
        Div => eps(a) && b.is_finite(),
        _ => false,
    };
    Ok(if keep { EPS } else { 0.0 })
}

/// Veelken–Ulbrich smoothing. The two first partials sum to one.
/// The mixed second partial is the negative of either diagonal.
pub(crate) fn smooth_min(sine: bool, a: f64, b: f64, mu: f64) -> (f64, [f64; 2], f64) {
    let delta = a - b;
    if delta.abs() >= mu {
        let w = if delta < 0. {
            1.
        } else if delta > 0. {
            0.
        } else {
            0.5
        };
        return (a.min(b), [w, 1. - w], 0.);
    }
    let z = delta / mu;
    let (h, d, dd) = if sine {
        use std::f64::consts::{FRAC_2_PI, FRAC_PI_2};
        let angle = FRAC_PI_2 * z;
        (
            1. - FRAC_2_PI * angle.cos(),
            angle.sin(),
            FRAC_PI_2 * angle.cos(),
        )
    } else {
        let t = z * z;
        ((3. + t * (6. - t)) / 8., 0.5 * z * (3. - t), 1.5 * (1. - t))
    };
    (
        0.5 * a + 0.5 * b - 0.5 * mu * h,
        [0.5 * (1. - d), 0.5 * (1. + d)],
        0.5 * dd / mu,
    )
}

/// Functions of GAMS that are an error here, but only where they are called.
pub fn without_support(name: &str) -> bool {
    matches!(
        name,
        "gdow" | "betareg" | "gammareg" | "heapfree" | "heaplimit"
    )
}

fn unknown(name: &str, line: usize) -> Diagnostic {
    let message = match name {
        "gdow" => "gdow() is not supported: the GAMS documentation does not say which number a day of the week has. mod(floor(d),7) of a serial day number d is 1 on a Monday and 0 on a Sunday".into(),
        "betareg" | "gammareg" => format!(
            "{name}() is not supported. Compute the values outside, as with scipy.special in embedded Python code, and read them as a parameter"
        ),
        "heapfree" | "heaplimit" => format!("{name} is not supported, as memory has no such limit here. heapSize gives the memory in use"),
        _ => format!("Unknown built-in function '{name}'"),
    };
    Diagnostic::new("EvaluationError", line, 0, message)
}

/// Whether a function exists and takes this number of arguments.
pub fn check_arguments(name: &str, count: usize, line: usize) -> Result<()> {
    let (lo, hi) = match name {
        "min" | "max" | "edist" => (1, 99),
        "ncpvupow" | "ncpvusin" | "centropy" => (2, 3),
        "poly" => (4, 22),
        "binomial" => (2, 2),
        "stodclib.pdfnormal" | "stodclib.cdfnormal" | "stodclib.icdfnormal" => (3, 3),
        "gamma" | "loggamma" | "errorf" | "fact" | "logit" => (1, 1),
        "beta" | "logbeta" => (2, 2),
        "round" | "slexp" | "sqexp" | "sllog10" | "sqlog10" | "slrec" | "sqrec" => (1, 2),
        "mod" | "power" | "div" | "div0" | "signpower" | "vcpower" | "rpower" | "cvpower"
        | "arctan2" => (2, 2),
        "exp" | "log" | "log10" | "log2" | "sqrt" | "abs" | "sqr" | "sin" | "cos" | "tan"
        | "arcsin" | "arccos" | "arctan" | "sinh" | "cosh" | "tanh" | "sigmoid" | "floor"
        | "ceil" | "trunc" | "frac" | "sign" | "mapval" | "entropy" => (1, 1),
        _ => match crate::calendar::arguments(name) {
            Some(n) => (n, n),
            None => return Err(unknown(name, line)),
        },
    };
    if !(lo..=hi).contains(&count) {
        let expected = if lo == hi {
            lo.to_string()
        } else if hi == 99 {
            format!("at least {lo}")
        } else {
            format!("{lo} or {hi}")
        };
        return Err(Diagnostic::eval(
            line,
            format!("{name}() expects {expected} argument(s), got {count}"),
        ));
    }
    Ok(())
}

pub fn call(name: &str, args: &[f64], line: usize) -> Result<f64> {
    check_arguments(name, args.len(), line)?;
    let error =
        |s: &str| Diagnostic::eval(line, format!("Math domain/overflow error in {name}(): {s}"));
    let a = args[0];
    let b = args.get(1).copied().unwrap_or(0.0);
    if name == "mapval" {
        return Ok(if is_na(a) {
            5.0
        } else if a.is_nan() {
            4.0
        } else if a == INF {
            6.0
        } else if a == -INF {
            7.0
        } else if eps(a) {
            8.0
        } else if a >= 1e301 {
            8.0 + (a / 1e301).round_ties_even()
        } else {
            0.0
        });
    }
    if name == "round" {
        if !a.is_finite() {
            return Ok(a);
        }
        if !b.is_finite() {
            return Err(Diagnostic::eval(
                line,
                "round() digits argument must be finite",
            ));
        }
        let scale = 10f64.powf(b.trunc());
        if scale.is_infinite() {
            return Err(error("math range error"));
        }
        if scale == 0.0 {
            return Err(error("float division by zero"));
        }
        let y = a * scale;
        if !y.is_finite() {
            return Ok(a);
        }
        return Ok((if a >= 0.0 {
            (y + 0.5).floor()
        } else {
            (y - 0.5).ceil()
        }) / scale
            + 0.0);
    }
    if name == "power" {
        return pow(a, b, true, line);
    }
    if name == "div" {
        return Ok(binary(Op::Div, a, b, line)? + 0.0);
    }
    if args.iter().any(|a| a.is_nan()) {
        return Ok(if args.iter().any(|&a| a.is_nan() && !is_na(a)) {
            UNDF
        } else {
            NA
        });
    }
    let y = match name {
        name if let Some(f) = Smoothing::from_name(name) => {
            let s = args.get(1).copied().unwrap_or_else(|| f.threshold());
            f.check(s, line)?;
            f.at(a, s)[0]
        }
        "stodclib.pdfnormal" | "stodclib.cdfnormal" | "stodclib.icdfnormal" => {
            crate::special::normal::evaluate(name, a, b, args[2], line)?
        }
        "gamma" => crate::special::gamma(a),
        "fact" => crate::special::gamma(a + 1.),
        "loggamma" if a <= 0. => {
            return Err(error(&format!(
                "loggamma needs an argument above 0, got {a:?}"
            )));
        }
        "loggamma" => crate::special::log_gamma(a),
        "beta" | "logbeta" if a <= 0. || b <= 0. => {
            return Err(error(&format!(
                "both arguments must be above 0, got {a:?} and {b:?}"
            )));
        }
        "beta" | "logbeta" => {
            use crate::special::{gamma, log_beta};
            // The gamma function overflows for large arguments.
            match name {
                "beta" if a + b < 150. => gamma(a) / gamma(a + b) * gamma(b),
                "beta" => log_beta(a, b).exp(),
                _ => log_beta(a, b),
            }
        }
        "logit" if !(a > 0. && a < 1.) => {
            return Err(error(&format!(
                "logit needs an argument between 0 and 1, got {a:?}"
            )));
        }
        "logit" => (a / (1. - a)).ln(),
        _ if crate::calendar::arguments(name).is_some() => {
            return crate::calendar::evaluate(name, args, line);
        }
        "binomial" if !(a > -1. && b > -1. && b < a + 1.) => {
            return Err(error("binomial(n,k) needs n > -1 and -1 < k < n + 1"));
        }
        "binomial" => crate::special::binomial(a, b),
        "errorf" => crate::special::normal_cdf(a)
            .ok_or_else(|| Diagnostic::gap(line, "normal CDF is unavailable in this build"))?,
        "poly" => args[1..].iter().rev().fold(0., |acc, c| acc * a + c),
        "edist" => {
            use crate::rational::Q;
            use num_traits::ToPrimitive;
            let mut sum = Q::default();
            for x in args {
                let Some(term) = Q::from_float(x * x) else {
                    if args.iter().any(|v| v.is_infinite()) {
                        return Ok(INF);
                    }
                    return Err(error("math range error"));
                };
                sum += term;
            }
            sum.to_f64()
                .ok_or_else(|| error("math range error"))?
                .sqrt()
        }
        "centropy" => {
            let z = args.get(2).copied().unwrap_or(1e-20);
            if a < 0. || b + z <= 0. || z < 0. {
                return Err(error("centropy(x,y,z) needs x >= 0, z >= 0 and y + z > 0"));
            }
            if a == 0. {
                0.
            } else {
                a * ((a + z) / (b + z)).ln()
            }
        }
        "ncpvupow" | "ncpvusin" => {
            let mu = args.get(2).copied().unwrap_or(0.);
            if mu < 0. {
                return Err(Diagnostic::eval(
                    line,
                    format!("{name}() requires a smoothing parameter mu >= 0, got {mu:?}"),
                ));
            }
            smooth_min(name == "ncpvusin", a, b, mu).0
        }
        "min" | "max" => {
            let v = args
                .iter()
                .copied()
                .fold(a, if name == "min" { f64::min } else { f64::max });
            return Ok(if v == 0.0 && args.iter().any(|&a| eps(a)) {
                EPS
            } else {
                v
            });
        }
        "exp" => a.exp(),
        "log" | "log10" | "log2" if a <= 0.0 => return Err(error("math domain error")),
        "log" => a.ln(),
        "log10" => a.log10(),
        "log2" => a.log2(),
        "sqrt" => a.sqrt(),
        "abs" => a.abs(),
        "sqr" => a * a,
        "sin" => a.sin(),
        "cos" => a.cos(),
        "tan" => a.tan(),
        "arcsin" => a.asin(),
        "arccos" => a.acos(),
        "arctan" => a.atan(),
        "sinh" => a.sinh(),
        "cosh" => a.cosh(),
        "tanh" => a.tanh(),
        "sigmoid" => {
            if a < 0.0 {
                a.exp() / (1.0 + a.exp())
            } else {
                1.0 / (1.0 + (-a).exp())
            }
        }
        "floor" | "ceil" | "trunc" if a.is_infinite() => {
            return Err(error("cannot convert float infinity to integer"));
        }
        "floor" => a.floor(),
        "ceil" => a.ceil(),
        "trunc" => a.trunc(),
        "frac" if a.is_infinite() => 0.0,
        "frac" => a.fract(),
        "sign" => flag(a > 0.0) - flag(a < 0.0),
        "mod" if b.abs() <= 1e-300 => {
            return Err(Diagnostic::eval(line, "Division by zero in mod()"));
        }
        "mod" => a % b,
        "div0" if b == 0.0 => 1e299,
        "div0" => binary(Op::Div, a, b, line)?,
        "rpower" | "vcpower" if a < 0.0 => return Err(error(&format!("negative base {a:?}"))),
        "cvpower" if a == 0.0 => 0.0,
        "rpower" | "vcpower" | "cvpower" => pow(a, b, false, line)?,
        "signpower" if b <= 0.0 => {
            return Err(error(&format!("the exponent {b:?} is not above 0")));
        }
        "signpower" => pow(a.abs(), b, false, line)?.copysign(a),
        "arctan2" if a == 0.0 && b == 0.0 => {
            return Err(Diagnostic::eval(line, "Domain error in arctan2(0, 0)"));
        }
        "arctan2" => (a + 0.0).atan2(b + 0.0),
        "entropy" if a == 0.0 => 0.0,
        "entropy" => -a * a.ln(),
        "slexp" | "sqexp" => {
            let s = args.get(1).copied().unwrap_or(150.0);
            if a <= s {
                a.exp()
            } else {
                s.exp()
                    * (1.0
                        + (a - s)
                        + if name == "sqexp" {
                            0.5 * (a - s).powi(2)
                        } else {
                            0.0
                        })
            }
        }
        _ => return Err(unknown(name, line)),
    };
    if y.is_nan() {
        // Their sums and products of infinities are undefined, not an error.
        if matches!(name, "poly" | "binomial") {
            return Ok(UNDF);
        }
        return Err(error("math domain error"));
    }
    if y.is_infinite() && args.iter().all(|a| a.is_finite()) {
        return Err(error("math range error"));
    }
    let keep = matches!(
        name,
        "abs"
            | "sqr"
            | "sqrt"
            | "trunc"
            | "floor"
            | "ceil"
            | "sign"
            | "sin"
            | "arctan"
            | "mod"
            | "rpower"
    );
    Ok(if y != 0.0 {
        y
    } else if keep && eps(a) {
        EPS
    } else {
        0.0
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn numeric_polynomial_distance_and_cross_entropy() {
        assert_eq!(call("poly", &[2., 1., 2., 3.], 7).unwrap(), 17.);
        let why = call("gyears", &[1.], 7).unwrap_err();
        assert_eq!(why.message, "Unknown built-in function 'gyears'");
        // Infinite arguments leave them undefined.
        for (name, args) in [("poly", &[INF, 0., 1., 1.][..]), ("binomial", &[INF, 2.])] {
            let value = call(name, args, 7).unwrap();
            assert_eq!(value.to_bits(), UNDF.to_bits());
        }
        assert_eq!(call("edist", &[3., 4.], 7).unwrap(), 5.);
        assert_eq!(call("centropy", &[2., 4.], 7).unwrap(), 2. * 0.5f64.ln());
        assert_eq!(call("centropy", &[0., 2., 0.], 7).unwrap(), 0.);
        assert_eq!(call("centropy", &[0., 0., 0.], 7).unwrap_err().line, 7);
    }

    #[test]
    fn smoothed_minimum_and_tie() {
        assert_eq!(call("ncpvupow", &[2., 2., 0.8], 1).unwrap(), 1.85);
        assert_eq!(call("ncpvusin", &[4., 2.], 1).unwrap(), 2.);
        assert_eq!(smooth_min(true, 3., 3., 0.), (3., [0.5, 0.5], 0.));
        assert!(call("ncpvusin", &[1., 2., -0.1], 1).is_err());
    }
    #[test]
    fn extended_range() {
        assert_eq!(binary(Op::Sub, INF, INF, 1).unwrap(), 0.0);
        assert!(truth(EPS));
        assert!(eps(binary(Op::Mul, EPS, 3.0, 1).unwrap()));
        assert!(!eps(binary(Op::Mul, EPS, 0.0, 1).unwrap()));
        assert_eq!(
            binary(Op::Mul, NA, UNDF, 1).unwrap().to_bits(),
            UNDF.to_bits()
        );
        assert_eq!(binary(Op::Div, 3.0, EPS, 3).unwrap_err().line, 3);
        assert_eq!(call("mapval", &[NA], 1).unwrap(), 5.0);
        assert_eq!(call("round", &[-1.25, 1.0], 1).unwrap(), -1.3);
    }
    #[test]
    fn numeric_literals() {
        assert!(eps(literal("1e-295", 1, Modes::default(), false).unwrap()));
        assert!(literal("undf", 1, Modes::default(), true).is_err());
    }
}
