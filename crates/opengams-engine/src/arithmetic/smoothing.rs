//! Linear and quadratic continuations of log10 and the reciprocal
//! below a fixed, positive threshold.
use crate::error::{Diagnostic, Result};
use std::f64::consts::LN_10;

#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum Smoothing {
    LinearLog,
    QuadraticLog,
    LinearReciprocal,
    QuadraticReciprocal,
}

impl Smoothing {
    pub fn from_name(name: &str) -> Option<Self> {
        Some(match name {
            "sllog10" => Self::LinearLog,
            "sqlog10" => Self::QuadraticLog,
            "slrec" => Self::LinearReciprocal,
            "sqrec" => Self::QuadraticReciprocal,
            _ => return None,
        })
    }
    pub fn name(self) -> &'static str {
        match self {
            Self::LinearLog => "sllog10",
            Self::QuadraticLog => "sqlog10",
            Self::LinearReciprocal => "slrec",
            Self::QuadraticReciprocal => "sqrec",
        }
    }
    pub fn logarithmic(self) -> bool {
        matches!(self, Self::LinearLog | Self::QuadraticLog)
    }
    pub fn threshold(self) -> f64 {
        if self.logarithmic() { 1e-150 } else { 1e-10 }
    }
    pub fn check(self, s: f64, line: usize) -> Result<()> {
        if !(s > 0. && s.is_finite()) {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "{}() requires a finite smoothing parameter s > 0, got {s:?}",
                    self.name()
                ),
            ));
        }
        Ok(())
    }

    /// The order of operations avoids premature overflow in s² and s³
    /// and preserves the reference's first derivative at the join.
    pub fn at(self, x: f64, s: f64) -> [f64; 3] {
        if x >= s {
            return if self.logarithmic() {
                [x.log10(), 1. / LN_10 / x, -(1. / x) / (LN_10 * x)]
            } else {
                [1. / x, -(1. / x) / x, 2. / x / x / x]
            };
        }
        let t = (x - s) / s;
        match self {
            Self::LinearLog => [s.log10() + t / LN_10, 1. / LN_10 / s, 0.],
            Self::QuadraticLog => [
                s.log10() + (t - 0.5 * t * t) / LN_10,
                (1. - t) / LN_10 / s,
                -(1. / s) / LN_10 / s,
            ],
            Self::LinearReciprocal => [(1. - t) / s, -(1. / s) / s, 0.],
            Self::QuadraticReciprocal => {
                [(1. - t + t * t) / s, (-1. + 2. * t) / s / s, 2. / s / s / s]
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn continuations_join_with_the_same_value_and_slope() {
        for f in [
            Smoothing::LinearLog,
            Smoothing::QuadraticLog,
            Smoothing::LinearReciprocal,
            Smoothing::QuadraticReciprocal,
        ] {
            let at = f.at(0.5, 0.5);
            let near = f.at(0.5_f64.next_down(), 0.5);
            assert!((at[0] - near[0]).abs() < 1e-14);
            assert!((at[1] - near[1]).abs() < 1e-14);
            assert_eq!(f.at(2., 0.5), f.at(2., 2.));
            assert_eq!(Smoothing::from_name(f.name()), Some(f));
        }
    }
}
