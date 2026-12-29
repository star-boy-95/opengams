//! Value, gradient and upper triangle of the local Hessian. Singular
//! evaluations propagate nonfinite numbers to the solver. Structural
//! zeroes never enter a derivative sum.
use super::Degree;
use std::f64::consts::{LN_2, LN_10};

#[cfg(feature = "native")]
use opengams_native::vector_math::{exp, ln, powers};
#[cfg(not(feature = "native"))]
fn exp(x: f64) -> f64 {
    x.exp()
}
#[cfg(not(feature = "native"))]
fn ln(x: f64) -> f64 {
    x.ln()
}
#[cfg(not(feature = "native"))]
fn powers(x: f64, p: f64) -> [f64; 3] {
    [x.powf(p), x.powf(p - 1.), x.powf(p - 2.)]
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) enum Kernel {
    Mul,
    Div,
    Pow,
    FixedPow(f64),
    SignPow(f64),
    Atan2,
    Binomial,
    Gamma,
    LogGamma,
    NormalCdf,
    SmoothMin(bool, f64),
    Smooth(crate::arithmetic::Smoothing, f64),
    Min,
    Max,
    Square,
    Sqrt,
    Exp,
    Log,
    Log10,
    Log2,
    Abs,
    Sin,
    Cos,
    Tan,
    Atan,
    Asin,
    Acos,
    Sinh,
    Cosh,
    Tanh,
    Sigmoid,
    Entropy,
}
pub(crate) struct Local {
    pub value: f64,
    pub first: [f64; 2],
    pub second: [f64; 3],
}
impl Kernel {
    pub(crate) fn unary(name: &str) -> Option<Self> {
        Some(match name {
            "sqr" => Self::Square,
            "sqrt" => Self::Sqrt,
            "exp" => Self::Exp,
            "log" => Self::Log,
            "log10" => Self::Log10,
            "log2" => Self::Log2,
            "abs" => Self::Abs,
            "sin" => Self::Sin,
            "cos" => Self::Cos,
            "tan" => Self::Tan,
            "arctan" => Self::Atan,
            "arcsin" => Self::Asin,
            "arccos" => Self::Acos,
            "sinh" => Self::Sinh,
            "cosh" => Self::Cosh,
            "tanh" => Self::Tanh,
            "sigmoid" => Self::Sigmoid,
            "entropy" => Self::Entropy,
            "gamma" => Self::Gamma,
            "loggamma" => Self::LogGamma,
            "errorf" => Self::NormalCdf,
            _ => return None,
        })
    }

    pub(super) fn structure(self) -> (u8, Degree) {
        use Kernel::*;
        match self {
            Mul => (2, Degree::Product),
            Div => (6, Degree::Other),
            Pow | Atan2 | Binomial | SmoothMin(..) => (7, Degree::Other),
            Min | Max | Abs => (0, Degree::Other),
            Square | FixedPow(2.) => (1, Degree::Square),
            _ => (1, Degree::Other),
        }
    }

    pub(crate) fn at(self, x: f64, y: f64) -> Local {
        use Kernel::*;
        let unary = |v, d, dd| Local {
            value: v,
            first: [d, 0.],
            second: [dd, 0., 0.],
        };
        match self {
            Smooth(f, s) => {
                let [v, d, dd] = f.at(x, s);
                unary(v, d, dd)
            }
            SmoothMin(sine, mu) => {
                let (value, first, c) = crate::arithmetic::smooth_min(sine, x, y, mu);
                Local {
                    value,
                    first,
                    second: [-c, c, -c],
                }
            }
            Mul => Local {
                value: x * y,
                first: [y, x],
                second: [0., 1., 0.],
            },
            Div => {
                let v = x / y;
                Local {
                    value: v,
                    first: [1. / y, -v / y],
                    second: [0., -1. / y / y, 2. * v / y / y],
                }
            }
            Pow => {
                let [v, p, second] = powers(x, y);
                let log = ln(x);
                Local {
                    value: v,
                    first: [y * p, v * log],
                    second: [y * (y - 1.) * second, p * (1. + y * log), v * log * log],
                }
            }
            Binomial => {
                let v = crate::special::binomial(x, y);
                let (pn, qn) = crate::special::psi(x + 1.);
                let (pk, qk) = crate::special::psi(y + 1.);
                let (pd, qd) = crate::special::psi(x - y + 1.);
                let (n, k) = (pn - pd, pd - pk);
                Local {
                    value: v,
                    first: [v * n, v * k],
                    second: [
                        v * (n * n + qn - qd),
                        v * (n * k + qd),
                        v * (k * k - qk - qd),
                    ],
                }
            }
            Gamma | LogGamma => {
                let (d, dd) = crate::special::psi(x);
                if self == Gamma {
                    let v = crate::special::gamma(x);
                    unary(v, v * d, v * (dd + d * d))
                } else {
                    unary(crate::special::log_gamma(x), d, dd)
                }
            }
            NormalCdf => {
                let v = crate::special::normal_cdf(x).unwrap_or(f64::NAN);
                let d = exp(-0.5 * x * x) / (2. * std::f64::consts::PI).sqrt();
                unary(v, d, -x * d)
            }
            SignPow(p) => {
                let [v, d, dd] = powers(x.abs(), p);
                let sign = f64::from(x > 0.) - f64::from(x < 0.);
                let q = p * (p - 1.);
                unary(sign * v, p * d, if q == 0. { 0. } else { q * sign * dd })
            }
            Atan2 => {
                let scale = x.abs().max(y.abs());
                let (u, v) = (y / scale, x / scale);
                let norm = u * u + v * v;
                let square = norm * norm;
                let inv = 1. / scale;
                let xx = (-2. * u * v / square) * inv * inv;
                Local {
                    value: if scale == 0. {
                        f64::NAN
                    } else {
                        (x + 0.).atan2(y + 0.)
                    },
                    first: [(u / norm) / scale, (-v / norm) / scale],
                    second: [xx, ((v * v - u * u) / square) * inv * inv, -xx],
                }
            }
            FixedPow(p) => {
                let q = p * (p - 1.);
                let [v, first, second] = powers(x, p);
                unary(
                    v,
                    if p == 0. { 0. } else { p * first },
                    if q == 0. { 0. } else { q * second },
                )
            }
            Min | Max => {
                let left = if self == Min { x <= y } else { x >= y };
                let value = if x.is_nan() || y.is_nan() {
                    f64::NAN
                } else if left {
                    x
                } else {
                    y
                };
                Local {
                    value,
                    first: if left { [1., 0.] } else { [0., 1.] },
                    second: [0.; 3],
                }
            }
            Square => unary(x * x, 2. * x, 2.),
            Sqrt => {
                let v = x.sqrt();
                unary(v, 0.5 / v, -0.25 / v / x)
            }
            Exp => {
                let v = exp(x);
                unary(v, v, v)
            }
            Log => unary(ln(x), 1. / x, -1. / x / x),
            Log10 => unary(x.log10(), 1. / LN_10 / x, -1. / LN_10 / x / x),
            Log2 => unary(x.log2(), 1. / LN_2 / x, -1. / LN_2 / x / x),
            Abs => unary(x.abs(), if x >= 0. { 1. } else { -1. }, 0.),
            Sin => {
                let (s, c) = x.sin_cos();
                unary(s, c, -s)
            }
            Cos => {
                let (s, c) = x.sin_cos();
                unary(c, -s, -c)
            }
            Tan => {
                let v = x.tan();
                let d = 1. / x.cos().powi(2);
                unary(v, d, 2. * v * d)
            }
            Atan => {
                let divisor = 1. + x * x;
                unary(
                    x.atan(),
                    if x.abs() > 1e154 {
                        1. / x / x
                    } else {
                        1. / divisor
                    },
                    -2. * (x / divisor) / divisor,
                )
            }
            Asin | Acos => {
                let a = 1. - x * x;
                let (v, sign) = if self == Asin {
                    (x.asin(), 1.)
                } else {
                    (x.acos(), -1.)
                };
                unary(v, sign * a.powf(-0.5), sign * x * a.powf(-1.5))
            }
            Sinh => {
                let v = x.sinh();
                unary(v, x.cosh(), v)
            }
            Cosh => {
                let v = x.cosh();
                unary(v, x.sinh(), v)
            }
            Tanh => {
                let v = x.tanh();
                let e = exp(-2. * x.abs());
                let d = 4. * (e / (1. + e).powi(2));
                unary(v, d, -2. * v * d)
            }
            Sigmoid => {
                let e = exp(-x.abs());
                let d = e / (1. + e).powi(2);
                unary(
                    if x >= 0. { 1. } else { e } / (1. + e),
                    d,
                    -d * (0.5 * x).tanh(),
                )
            }
            Entropy => unary(if x == 0. { 0. } else { -x * ln(x) }, -1. - ln(x), -1. / x),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Kernel;
    #[test]
    fn signed_power_curvature_is_odd() {
        let f = Kernel::SignPow(2.).at(-3., 0.);
        assert_eq!((f.value, f.first[0], f.second[0]), (-9., 6., -2.));
        assert_eq!(Kernel::SignPow(1.).at(0., 0.).first[0], 1.);
        assert!(!Kernel::SignPow(0.5).at(0., 0.).first[0].is_finite());
        assert!(!Kernel::Atan2.at(0., 0.).value.is_finite());
    }
    #[test]
    fn finite_difference_each_smooth_kernel() {
        use Kernel::*;
        for op in [
            Mul,
            Div,
            Pow,
            FixedPow(3.2),
            SignPow(2.5),
            Smooth(crate::arithmetic::Smoothing::LinearLog, 1.),
            Smooth(crate::arithmetic::Smoothing::QuadraticLog, 1.),
            Smooth(crate::arithmetic::Smoothing::LinearReciprocal, 1.),
            Smooth(crate::arithmetic::Smoothing::QuadraticReciprocal, 1.),
            Smooth(crate::arithmetic::Smoothing::QuadraticReciprocal, 0.3),
            Binomial,
            Gamma,
            LogGamma,
            #[cfg(all(feature = "native", unix))]
            NormalCdf,
            Atan2,
            SmoothMin(true, 1.2),
            SmoothMin(false, 1.2),
            Min,
            Max,
            Square,
            Sqrt,
            Exp,
            Log,
            Log10,
            Log2,
            Abs,
            Sin,
            Cos,
            Tan,
            Atan,
            Asin,
            Acos,
            Sinh,
            Cosh,
            Tanh,
            Sigmoid,
            Entropy,
        ] {
            let (x, y, h) = (0.61, 1.3, 1e-5);
            let f = op.at(x, y);
            let a = op.at(x - h, y);
            let b = op.at(x + h, y);
            let c = op.at(x, y - h);
            let d = op.at(x, y + h);
            for (p, q, v) in [
                (b.value, a.value, f.first[0]),
                (d.value, c.value, f.first[1]),
                (b.first[0], a.first[0], f.second[0]),
                (b.first[1], a.first[1], f.second[1]),
                (d.first[0], c.first[0], f.second[1]),
                (d.first[1], c.first[1], f.second[2]),
            ] {
                assert!(
                    ((p - q) / (2. * h) - v).abs() < 2e-8,
                    "{op:?} derivative {v}"
                );
            }
        }
    }

    #[test]
    fn constant_power_and_one_sided_kinks() {
        assert_eq!(Kernel::FixedPow(1.).at(0., 0.).second, [0.; 3]);
        assert_eq!(Kernel::FixedPow(0.).at(0., 0.).first, [0.; 2]);
        assert_eq!(Kernel::Abs.at(0., 0.).first[0], 1.);
        assert_eq!(Kernel::Min.at(2., 2.).first, [1., 0.]);
        assert_eq!(Kernel::Max.at(2., 2.).first, [1., 0.]);
    }
}
