//! Normal distribution functions in the built-in stodclib namespace.
//! Preserve the reference's order of operations, including its rounding
//! of the two tails of the CDF to 0 and 1.
use crate::error::{Diagnostic, Result};
use std::f64::consts::{SQRT_2, TAU};

pub(crate) fn evaluate(name: &str, x: f64, mean: f64, sigma: f64, line: usize) -> Result<f64> {
    let invalid = |why: &str| {
        Diagnostic::eval(
            line,
            format!("Math domain/overflow error in {name}(): {why}"),
        )
    };
    if sigma < 0. {
        return Err(invalid("sigma must be non-negative"));
    }
    let diff = x - mean;
    match name {
        "stodclib.pdfnormal" => {
            let variance = sigma * sigma;
            if variance == 0. {
                return Err(invalid("pdf() not defined when sigma is zero"));
            }
            Ok((diff * diff / (-2. * variance)).exp() / (TAU * variance).sqrt())
        }
        "stodclib.cdfnormal" => {
            if sigma == 0. {
                return Err(invalid("cdf() not defined when sigma is zero"));
            }
            let erf = erf(diff / (sigma * SQRT_2))
                .ok_or_else(|| Diagnostic::gap(line, "normal CDF is unavailable in this build"))?;
            Ok(0.5 * (1. + erf))
        }
        "stodclib.icdfnormal" => {
            if x <= 0. || x >= 1. {
                return Err(invalid("p must be in the range 0.0 < p < 1.0"));
            }
            Ok(mean + sigma * quantile(x))
        }
        _ => Err(Diagnostic::gap(line, format!("function {name}()"))),
    }
}

#[cfg(feature = "native")]
fn erf(x: f64) -> Option<f64> {
    opengams_native::erf(x)
}
#[cfg(not(feature = "native"))]
fn erf(_x: f64) -> Option<f64> {
    None
}

/// M. J. Wichura, Algorithm AS 241 (1988). Each row lists coefficients
/// from the constant term up. Evaluate the smaller tail directly to keep
/// the logarithm defined all the way down to subnormal probabilities.
fn quantile(p: f64) -> f64 {
    fn polynomial(x: f64, coefficients: [f64; 8]) -> f64 {
        coefficients
            .into_iter()
            .rev()
            .fold(0., |acc, c| acc * x + c)
    }
    let q = p - 0.5;
    if q.abs() <= 0.425 {
        let r = 0.180625 - q * q;
        let a = polynomial(
            r,
            [
                3.3871328727963665,
                133.14166789178438,
                1971.5909503065513,
                13731.69376550946,
                45921.95393154987,
                67265.7709270087,
                33430.57558358813,
                2509.0809287301227,
            ],
        );
        let b = polynomial(
            r,
            [
                1.,
                42.31333070160091,
                687.1870074920579,
                5394.196021424751,
                21213.794301586597,
                39307.89580009271,
                28729.085735721943,
                5226.495278852854,
            ],
        );
        return q * a / b;
    }
    let tail = if q < 0. { p } else { 1. - p };
    let radius = (-tail.ln()).sqrt();
    let z = if radius <= 5. {
        let r = radius - 1.6;
        let c = polynomial(
            r,
            [
                1.4234371107496835,
                4.630337846156546,
                5.769497221460691,
                3.6478483247632045,
                1.2704582524523684,
                0.2417807251774506,
                0.022723844989269184,
                0.0007745450142783414,
            ],
        );
        let d = polynomial(
            r,
            [
                1.,
                2.053191626637759,
                1.6763848301838038,
                0.6897673349851,
                0.14810397642748008,
                0.015198666563616457,
                0.0005475938084995345,
                1.0507500716444169e-09,
            ],
        );
        c / d
    } else {
        let r = radius - 5.;
        let e = polynomial(
            r,
            [
                6.657904643501103,
                5.463784911164114,
                1.7848265399172913,
                0.29656057182850487,
                0.026532189526576124,
                0.0012426609473880784,
                2.7115555687434876e-05,
                2.0103343992922881e-07,
            ],
        );
        let f = polynomial(
            r,
            [
                1.,
                0.599832206555888,
                0.1369298809227358,
                0.014875361290850615,
                0.0007868691311456133,
                1.8463183175100548e-05,
                1.421511758316446e-07,
                2.0442631033899397e-15,
            ],
        );
        e / f
    };
    z.copysign(q)
}
