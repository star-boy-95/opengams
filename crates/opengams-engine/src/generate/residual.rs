//! Numeric residuals and directed bounds on the equation as written.
//! A narrow interval can improve the value used by a search or a report.
//! A certificate must always check the whole interval.
use super::Row;
use std::borrow::Cow;
use std::collections::BTreeMap;

pub(crate) fn ulp(x: f64) -> f64 {
    let a = x.abs();
    if a == f64::MAX {
        a - a.next_down()
    } else {
        a.next_up() - a
    }
}

pub(crate) struct Evaluation<'a> {
    pub value: f64,
    pub gradient: Cow<'a, BTreeMap<usize, f64>>,
}

impl Row {
    pub(crate) fn evaluate(&self, x: &[f64]) -> Option<Evaluation<'_>> {
        self.evaluate_with(x, |_| {})
    }

    pub(crate) fn evaluate_with(
        &self,
        x: &[f64],
        visit: impl FnMut(usize),
    ) -> Option<Evaluation<'_>> {
        let mut at = self.with_all_slopes(x, visit)?;
        // The interpreted nonlinear gradient drops flat slopes. The
        // compiled derivative schedule used by IPOPT retains them.
        if let Cow::Owned(g) = &mut at.gradient {
            g.retain(|_, g| g.abs() > 1e-18);
        }
        Some(at)
    }

    /// The same with every slope. A row of tiny terms, like the square of a
    /// quantity of 1e-20, has no others, and a question about the size of its
    /// terms needs them.
    pub(crate) fn with_all_slopes(
        &self,
        x: &[f64],
        visit: impl FnMut(usize),
    ) -> Option<Evaluation<'_>> {
        let (value, gradient) = if let Some(a) = &self.affine {
            (a.value(x)?, Cow::Borrowed(&a.terms))
        } else {
            let (v, g) =
                crate::algebra::activity::gradient_with(&self.folded, x, self.line, visit).ok()?;
            (v, Cow::Owned(g))
        };
        value.is_finite().then_some(Evaluation { value, gradient })
    }

    #[cfg(feature = "native")]
    pub(crate) fn interval(&self, x: &[f64]) -> Option<[f64; 2]> {
        crate::tape::enclosure::original(&self.expression, x)
            .or_else(|| crate::proof::affine_enclosure(&self.expression, x))
    }

    /// The part of a small enclosed residual that its binary64 value
    /// misses. A residual above the tolerance is a violation in any case.
    #[cfg(feature = "native")]
    pub(crate) fn hidden(&self, x: &[f64], [lo, hi]: [f64; 2]) -> f64 {
        Self::hidden_at(self.residual(x).unwrap_or(f64::NAN), [lo, hi])
    }

    #[cfg(feature = "native")]
    pub(crate) fn hidden_at(seen: f64, [lo, hi]: [f64; 2]) -> f64 {
        let missed = (lo - seen).max(seen - hi);
        if missed > 0. && missed.is_finite() && lo.max(-hi) <= 1e-6 {
            missed.next_up()
        } else {
            0.
        }
    }

    /// Terms that cancel in binary64, as in (1e16+1-1e16-1)*x, leave a
    /// wrong coefficient behind. Return the largest slope that the row as
    /// written can have along a column, if the given one is far above it.
    #[cfg(feature = "native")]
    pub(crate) fn lost_slope(&self, x: &[f64], j: usize, slope: f64) -> Option<f64> {
        let [lo, hi] = self.interval(x)?;
        let h = 1e-6 * if x[j] == 0. { 1e-3 } else { x[j].abs() };
        let mut y = x.to_vec();
        let mut most = None;
        for at in [x[j] - h, x[j] + h] {
            y[j] = at;
            let change = self
                .interval(&y)
                .map(|[a, b]| (b - lo).abs().max((a - hi).abs()) / (at - x[j]).abs());
            most = change.into_iter().chain(most).reduce(f64::max);
            // A curved row has another slope a little further on.
            if most.is_some_and(|v| v.is_nan() || v >= 0.5 * slope.abs()) {
                return None;
            }
        }
        most
    }

    #[cfg(feature = "native")]
    pub(crate) fn middle(&self, x: &[f64]) -> Option<f64> {
        if let Some(value) = crate::decimal::middle(&self.expression, x) {
            return Some(value);
        }
        let [l, h] = self.interval(x)?;
        (h - l <= 1e-9f64.max(4. * ulp(l))).then_some(if l == h { l } else { l * 0.5 + h * 0.5 })
    }

    pub(crate) fn accurate(&self, x: &[f64], at: &Evaluation<'_>) -> f64 {
        let grad = &at.gradient;
        if !grad.is_empty() {
            let scale = grad
                .iter()
                .fold(self.rhs.abs(), |v, (&i, &g)| v.max((g * x[i]).abs()));
            let threshold = if self.affine.is_none() {
                1e-9
            } else {
                grad.values().map(|g| g.abs()).fold(f64::INFINITY, f64::min) * 1e-12
            };
            if grad.len() as f64 * ulp(scale) > threshold {
                #[cfg(feature = "native")]
                if let Some(value) = self.middle(x) {
                    return value;
                }
            }
        }
        at.value
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn spacing_of_binary64_points() {
        use super::ulp;
        assert_eq!(ulp(0.), f64::from_bits(1));
        assert_eq!(ulp(-1.), f64::EPSILON);
        assert!(ulp(f64::MAX).is_finite());
    }
}
