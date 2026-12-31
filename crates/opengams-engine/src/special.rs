//! Gamma family and the Gaussian CDF. Scalar evaluation uses the same
//! double-precision Lanczos approximation as the reference interpreter.
//! Independent verification uses directed MPFR functions instead.
pub(crate) mod normal;
use num_traits::{One, ToPrimitive};
use std::f64::consts::PI;

const G: f64 = 6.02468004077673;

/// For t=x+g-1/2 interpolate Gamma(x) * exp(t) / t^(x-1/2) at the
/// integers 1 through 13 after multiplying by D(x)=x(x+1)...(x+11).
/// Coefficients were generated at 100 decimal digits and rounded once.
fn lanczos(x: f64) -> f64 {
    const P: [f64; 13] = [
        23531376880.41076,
        42919803642.6491,
        35711959237.35567,
        17921034426.03721,
        6039542586.352028,
        1439720407.3117216,
        248874557.86205417,
        31426415.585400194,
        2876370.6289353725,
        186056.26539522348,
        8071.672002365816,
        210.82427775157936,
        2.5066282746310002,
    ];
    const D: [f64; 13] = [
        0., 39916800., 120543840., 150917976., 105258076., 45995730., 13339535., 2637558., 357423.,
        32670., 1925., 66., 1.,
    ];
    let evaluate = |a: [f64; 13]| {
        if x < 5. {
            a.into_iter().rev().fold(0., |s, c| s * x + c)
        } else {
            a.into_iter().fold(0., |s, c| s / x + c)
        }
    };
    evaluate(P) / evaluate(D)
}

fn sin_pi(x: f64) -> f64 {
    let a = x % 2.;
    match (2. * a).round_ties_even() as i32 {
        0 => (PI * a).sin(),
        1 => (PI * (a - 0.5)).cos(),
        2 => (PI * (1. - a)).sin(),
        3 => -(PI * (a - 1.5)).cos(),
        _ => (PI * (a - 2.)).sin(),
    }
}

pub fn gamma(x: f64) -> f64 {
    if x == f64::INFINITY {
        return x;
    }
    if !x.is_finite() || x <= 0. && x.fract() == 0. {
        return f64::NAN;
    }
    let a = x.abs();
    if a < 1e-20 {
        return 1. / x;
    }
    if x > 0. && x <= 23. && x.fract() == 0. {
        return (2..x as i32).map(f64::from).product();
    }
    if a > 200. {
        return if x > 0. {
            f64::INFINITY
        } else {
            0f64.copysign(-sin_pi(a))
        };
    }
    // Correct the low bits lost when forming the argument of exp and pow.
    let shift = G - 0.5;
    let t = a + shift;
    let lost = if a <= shift {
        (t - shift) - a
    } else {
        (t - a) - shift
    };
    let correction = lost * G / t;
    let mut value = if x > 0. {
        lanczos(a) / t.exp()
    } else {
        -PI / sin_pi(a) / a * t.exp() / lanczos(a)
    };
    let times = |v: f64, k: f64| if x > 0. { v * k } else { v / k };
    value += if x > 0. {
        value * correction
    } else {
        -value * correction
    };
    if a < 140. {
        times(value, t.powf(a - 0.5))
    } else {
        let root = t.powf(0.5 * a - 0.25);
        times(times(value, root), root)
    }
}

pub fn log_gamma(x: f64) -> f64 {
    if x <= 0. {
        return f64::NAN;
    }
    if x == 1. || x == 2. {
        return 0.;
    }
    if x < 1e-20 {
        return -x.ln();
    }
    lanczos(x).ln() - G + (x - 0.5) * ((x + G - 0.5).ln() - 1.)
}

/// What Stirling's formula leaves out of `log_gamma(x)`, for x from 10 on.
fn stirling_rest(x: f64) -> f64 {
    let q = 1. / (x * x);
    let terms = [
        1. / 12.,
        -1. / 360.,
        1. / 1260.,
        -1. / 1680.,
        1. / 1188.,
        -691. / 360_360.,
        1. / 156.,
    ];
    terms.iter().rev().fold(0., |sum, c| sum * q + c) / x
}

/// `log_gamma(a) + log_gamma(b) - log_gamma(a + b)`, without the difference
/// of large numbers in which all digits can cancel.
pub fn log_beta(a: f64, b: f64) -> f64 {
    let (p, q) = (a.min(b), a.max(b));
    if q < 10. {
        return log_gamma(p) + log_gamma(q) - log_gamma(p + q);
    }
    let share = p / (p + q);
    let rest = stirling_rest(q) - stirling_rest(p + q);
    if p < 10. {
        log_gamma(p) + rest + p - p * (p + q).ln() + (q - 0.5) * (-share).ln_1p()
    } else {
        let half_log_tau = 0.5 * std::f64::consts::TAU.ln();
        half_log_tau - 0.5 * q.ln()
            + stirling_rest(p)
            + rest
            + (p - 0.5) * share.ln()
            + q * (-share).ln_1p()
    }
}

pub fn binomial(n: f64, k: f64) -> f64 {
    if !(n > -1. && k > -1. && k < n + 1.) {
        return f64::NAN;
    }
    if n.fract() == 0. && k.fract() == 0. && n <= 1000. {
        let (n, k) = (n as u32, k.min(n - k) as u32);
        let mut exact = num_rational::BigRational::one().to_integer();
        for j in 1..=k {
            exact = exact * (n + 1 - j) / j;
        }
        return exact.to_f64().unwrap_or(f64::INFINITY);
    }
    (log_gamma(n + 1.) - log_gamma(k + 1.) - log_gamma(n - k + 1.)).exp()
}

#[cfg(feature = "native")]
pub fn normal_cdf(x: f64) -> Option<f64> {
    Some(0.5 * opengams_native::erfc(-x / std::f64::consts::SQRT_2)?)
}
#[cfg(not(feature = "native"))]
pub fn normal_cdf(_x: f64) -> Option<f64> {
    None
}

/// First and second derivatives of ln(abs(Gamma)). Shift the argument
/// with the recurrence, then evaluate the Bernoulli expansions together.
pub fn psi(mut x: f64) -> (f64, f64) {
    if !x.is_finite() {
        return (f64::NAN, f64::NAN);
    }
    if x <= 0. {
        let r = x - (x + 0.5).floor();
        if r == 0. {
            return (f64::NAN, f64::NAN);
        }
        let (p, q) = psi(1. - x);
        let (cot, csc) = if r.abs() == 0.5 {
            (0., PI)
        } else {
            let (s, c) = (PI * r).sin_cos();
            (PI * (c / s), PI / s)
        };
        return (p - cot, csc * csc - q);
    }
    let (mut p, mut q) = (0., 0.);
    while x < 12. {
        let inv = 1. / x;
        p -= inv;
        q += inv * inv;
        x += 1.;
    }
    let inv = 1. / x;
    let u = inv * inv;
    let mut d = 0.;
    let mut dd = 0.;
    for (i, c) in [
        1. / 6.,
        -1. / 30.,
        1. / 42.,
        -1. / 30.,
        5. / 66.,
        -691. / 2730.,
        7. / 6.,
        -3617. / 510.,
    ]
    .into_iter()
    .enumerate()
    .rev()
    {
        d = d * u - c / (2 * (i + 1)) as f64;
        dd = dd * u + c;
    }
    (
        p + x.ln() - 0.5 * inv + u * d,
        q + inv * (1. + 0.5 * inv + u * dd),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn log_beta_of_whole_numbers() {
        // From 1/beta(a,b) = b*binomial(a+b-1,a-1) in exact arithmetic.
        for (a, b, exact) in [
            (3.0, 12.0, -6.9957661563048505),
            (9.0, 9.0, -12.295867644646389),
            (9.0, 11.0, -13.630868711378728),
            (1.0, 10.0, -2.302585092994046),
            (10.0, 10.0, -13.736229227036555),
            (12.0, 3000.0, -78.59607490847267),
            (200.0, 300.0, -337.9801130654647),
            (2.0, 1000000000000.0, -55.262042231858096),
            (7.0, 1000000000000000.0, -235.19218355236472),
            (5000.0, 5000.0, -6934.464865071676),
        ] {
            for got in [super::log_beta(a, b), super::log_beta(b, a)] {
                assert!((got / exact - 1_f64).abs() < 2e-14, "{a} {b} {got} {exact}");
            }
        }
        // Two sides of the limit between the formulas.
        for p in [0.01, 0.5, 9.999_999_999_999] {
            let step = super::log_beta(p, 10.) - super::log_beta(p, 9.999_999_999_999);
            assert!(step.abs() < 1e-11, "{p} {step}");
        }
    }
    #[test]
    fn exact_special_values_and_reflection() {
        assert_eq!(gamma(5.), 24.);
        assert_eq!(gamma(0.5), 1.7724538509055159);
        assert_eq!(gamma(-0.5), -3.544907701811032);
        assert_eq!(gamma(0.3), 2.991568987687591);
        assert_eq!(log_gamma(10.), 12.801827480081467);
        assert_eq!(log_gamma(1.), 0.);
        assert!(gamma(-2.).is_nan());
        assert_eq!(binomial(5., 2.), 10.);
        assert_eq!(binomial(100., 50.), 1.008913445455642e29);
        assert!((binomial(4.5, 2.) - 7.875).abs() < 1e-13);
        assert!(binomial(2., 4.).is_nan());
    }
}
