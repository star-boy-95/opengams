//! Transport coefficient errors through the actual nonlinear operations.
//! For every result, enclose both forms on the same variable box, and
//! separately bound their difference at the *same* point of that box.
//! Merely comparing the two output intervals would lose that dependence.
use super::{Atoms, B, Kernel, Limits, ONE, Poly, Problem, Range, apply};
use std::collections::BTreeMap;

/// The usual neighborhood of a point, half its size to either side.
const WIDE: f64 = 0.5;

struct Effect {
    // None gives no finite magnitude bound. An unchanged operand can
    // still contribute exactly zero error on an unbounded interval.
    span: Option<Range>,
    error: f64,
}

fn magnitude(x: &Range) -> Option<f64> {
    let [a, b] = x.ends()?;
    Some(a.abs().max(b.abs()))
}

fn size(x: Option<&Range>) -> f64 {
    x.and_then(magnitude).unwrap_or(f64::INFINITY)
}

// Arguments are nonnegative upper bounds. In particular 0 * infinity
// here means an identically zero error whatever the size of the factor.
fn times(a: f64, b: f64) -> f64 {
    if a == 0. || b == 0. {
        0.
    } else {
        (a * b).next_up()
    }
}

fn plus(a: f64, b: f64) -> f64 {
    if a == 0. || b == 0. {
        a.max(b)
    } else {
        (a + b).next_up()
    }
}

impl Effect {
    fn product_error(&self, b: &Self) -> f64 {
        plus(
            times(self.error, size(b.span.as_ref())),
            times(b.error, size(self.span.as_ref())),
        )
    }

    fn product(&self, b: &Self, square: bool) -> Option<Range> {
        let a = self.span.as_ref()?;
        if square {
            a.binary(B::Pow, &Range::number(2.)?)
        } else {
            a.binary(B::Mul, b.span.as_ref()?)
        }
    }
}

struct Domain<'a> {
    p: &'a Problem,
    point: Option<&'a [f64]>,
    /// Half the width of the box about the point, relative to its size.
    reach: f64,
    lost_only: bool,
    /// The rounding of the constant of the row counts.
    constant: bool,
    repeated: Option<&'a super::repeated::Repeated>,
    values: BTreeMap<usize, Effect>,
}

impl Domain<'_> {
    fn factor(&self, j: usize) -> Option<Effect> {
        let span = if j == ONE {
            Some(Range::number(1.)?)
        } else if let Some(col) = self.p.cols.get(j) {
            let (mut lo, mut hi) = (col.lo, col.up);
            if let Some(point) = self.point {
                let x = point[j];
                let half = self.reach * x.abs();
                let reach = if half == 0. {
                    1e-3 * (2. * self.reach)
                } else {
                    half.next_up()
                };
                lo = x.min(lo.max((x - reach).next_down()));
                hi = x.max(hi.min((x + reach).next_up()));
            }
            if lo.is_finite() && hi.is_finite() && lo <= hi {
                Some(Range::number(lo)?.hull(Range::number(hi)?))
            } else {
                None
            }
        } else {
            let y = self.values.get(&j)?;
            return Some(Effect {
                span: y.span.as_ref().and_then(|v| v.scale(1.)),
                error: y.error,
            });
        };
        Some(Effect { span, error: 0. })
    }

    fn difference(&self, written: &Range, compiled: &Range, total: Option<&Range>) -> Option<f64> {
        if written.same_point(compiled) {
            return Some(0.);
        }
        let delta = magnitude(&written.binary(B::Sub, compiled)?)?;
        // Only a proved relative perturbation can use the local box.
        let mut lower = compiled.abs()?.ends()?[0];
        if let Some(total) = total {
            lower = lower.min(total.abs()?.ends()?[0]);
        }
        if self.lost_only && delta <= (1e-12 * lower).next_down() {
            return Some(0.);
        }
        Some(delta)
    }

    fn polynomial(
        &self,
        written: &Poly,
        compiled: &Poly,
        root: bool,
        budget: &mut usize,
    ) -> Option<Effect> {
        let zero = Range::number(0.)?;
        let mut result = Effect {
            span: if root { None } else { Some(Range::number(0.)?) },
            error: 0.,
        };
        let totals = if let Some(names) = self.repeated
            && compiled.terms.len() > 1
        {
            *budget = budget.checked_sub(compiled.terms.len())?;
            Some((names, names.totals(compiled)?))
        } else {
            None
        };
        let extra = compiled
            .terms
            .keys()
            .filter(|k| !written.terms.contains_key(*k));
        for key in written.terms.keys().chain(extra) {
            *budget = budget.checked_sub(1)?;
            let w = written.terms.get(key).unwrap_or(&zero);
            let c = compiled.terms.get(key).unwrap_or(&zero);
            let total = totals
                .as_ref()
                .map(|(names, group)| group.terms.get(&names.key(*key)).unwrap_or(&zero));
            let delta = if root && !self.constant && !self.lost_only && *key == [ONE, ONE] {
                0.
            } else {
                self.difference(w, c, total)?
            };
            let a = self.factor(key[0])?;
            let b = self.factor(key[1])?;
            // |w uv - c u'v'| <= |w-c| |uv| + |c| |uv-u'v'|.
            let inherited = times(magnitude(c)?, a.product_error(&b));
            if delta == 0. && result.span.is_none() {
                result.error = plus(result.error, inherited);
                continue;
            }
            let product = a.product(&b, key[0] == key[1]);
            result.error = plus(
                result.error,
                plus(inherited, times(delta, size(product.as_ref()))),
            );
            result.span = result.span.and_then(|total| {
                let coefficient = w.scale(1.)?.hull(c.scale(1.)?);
                total.binary(B::Add, &coefficient.binary(B::Mul, product.as_ref()?)?)
            });
        }
        Some(result)
    }

    fn operation(
        &self,
        k: Kernel,
        x: Effect,
        y: Option<Effect>,
        power: Option<&Range>,
        ratio: Option<Range>,
    ) -> Option<Effect> {
        use Kernel::*;
        let a = x.span.as_ref();
        let b = y.as_ref().and_then(|y| y.span.as_ref());
        let dx = x.error;
        let dy = y.as_ref().map_or(0., |y| y.error);
        let mut span = a.and_then(|x| apply(k, x, b));
        if let FixedPow(c) = k {
            let mut exponent = Range::number(c)?;
            let mut dp = 0.;
            if let Some(actual) = power {
                dp = self.difference(actual, &exponent, None)?;
                exponent = exponent.hull(actual.scale(1.)?);
                span = a.and_then(|x| x.binary(B::Pow, &exponent));
            }
            // Bound the two partial derivatives throughout the entire
            // hull, including intermediate exponents between the forms.
            let mut error = 0.;
            if dx != 0. {
                let slope = a.and_then(|base| {
                    let one_less = exponent.binary(B::Sub, &Range::number(1.)?)?;
                    exponent.binary(B::Mul, &base.binary(B::Pow, &one_less)?)
                });
                error = times(dx, size(slope.as_ref()));
            }
            if dp != 0. {
                let log = apply(Log, a?, None)?;
                let sensitivity = span.as_ref()?.binary(B::Mul, &log)?;
                error = plus(error, times(dp, magnitude(&sensitivity)?));
            }
            return Some(Effect { span, error });
        }
        if dx == 0. && dy == 0. {
            return Some(Effect { span, error: 0. });
        }
        let error = match k {
            Mul => x.product_error(y.as_ref()?),
            // |x/y - u/v| <= |x-u|/|y| + |u/v| |y-v|/|y|. Without a finite
            // reciprocal the divisor can reach a pole in the box.
            Div => {
                let reciprocal = magnitude(&Range::number(1.)?.binary(B::Div, b?)?)?;
                let moved = times(size(span.as_ref()), times(dy, reciprocal));
                plus(times(dx, reciprocal), moved)
            }
            Min | Max => dx.max(dy),
            Abs | Sin | Cos | Atan | Tanh | Sigmoid => dx,
            Square => times(dx, times(2., size(a))),
            Exp => times(dx, size(span.as_ref())),
            // Both partial derivatives of x**y over the whole box. Only a
            // positive base has them for every exponent.
            Pow => {
                let (base, exponent) = (a?, b?);
                if base.ends()?[0] <= 0. {
                    return None;
                }
                let less = exponent.binary(B::Sub, &Range::number(1.)?)?;
                let slope = exponent.binary(B::Mul, &base.binary(B::Pow, &less)?)?;
                let bend = span.as_ref()?.binary(B::Mul, &apply(Log, base, None)?)?;
                plus(times(dx, magnitude(&slope)?), times(dy, magnitude(&bend)?))
            }
            Sinh | Cosh => times(dx, magnitude(&apply(Cosh, a?, None)?)?),
            Log | Log2 | Log10 => {
                if let Some(ratio) = ratio {
                    // For a positive scaling the domains coincide, even
                    // if the box itself reaches zero. log(u/v) is exact.
                    magnitude(&apply(k, &ratio, None)?)?
                } else {
                    if a?.ends()?[0] <= 0. {
                        return None;
                    }
                    // 1.5 also bounds the change of base for log2.
                    times(dx, magnitude(&Range::number(1.5)?.binary(B::Div, a?)?)?)
                }
            }
            Sqrt => {
                if a?.ends()?[0] < 0. && ratio.is_none() {
                    return None;
                }
                // |sqrt(x)-sqrt(y)| <= sqrt(|x-y|), including at zero.
                magnitude(&apply(Sqrt, &Range::number(dx)?, None)?)?
            }
            _ => return None,
        };
        Some(Effect { span, error })
    }

    // Only a single matching monomial of original columns is eligible.
    // A changed nested operation need not have the same zero set.
    fn ratio(&self, written: &Poly, compiled: &Poly) -> Option<Range> {
        if written.terms.len() != 1 || compiled.terms.len() != 1 {
            return None;
        }
        let (key, c) = written.terms.first_key_value()?;
        if !key.iter().all(|&j| j == ONE || j < self.p.cols.len()) {
            return None;
        }
        let factor = c.binary(B::Div, compiled.terms.get(key)?)?;
        (factor.ends()?[0] > 0.).then_some(factor)
    }

    fn bound(
        mut self,
        atoms: &Atoms,
        written: &Poly,
        compiled: &Poly,
        budget: &mut usize,
    ) -> Option<f64> {
        for op in &atoms.pending {
            let parts = atoms.changes.get(&op.result);
            let a = atoms.inputs.get(&op.left)?;
            let lhs = parts.map_or(a, |p| &p.left);
            let x = self.polynomial(lhs, a, false, budget)?;
            let y = if let Some(j) = op.right {
                let b = atoms.inputs.get(&j)?;
                let rhs = parts.and_then(|p| p.right.as_ref()).unwrap_or(b);
                Some(self.polynomial(rhs, b, false, budget)?)
            } else {
                None
            };
            let exponent = parts.and_then(|p| p.exponent.as_ref());
            let ratio = if x.error > 0.
                && matches!(
                    op.kernel,
                    Kernel::Log | Kernel::Log2 | Kernel::Log10 | Kernel::Sqrt
                ) {
                self.ratio(lhs, a)
            } else {
                None
            };
            let value = self.operation(op.kernel, x, y, exponent, ratio)?;
            // An unbounded perturbation may include a new pole. Do not
            // let a subsequent zero multiplier erase that uncertainty.
            if !value.error.is_finite() {
                return Some(f64::INFINITY);
            }
            self.values.insert(op.result, value);
        }
        Some(self.polynomial(written, compiled, true, budget)?.error)
    }
}

impl Atoms {
    /// Bound the effect of the coefficients that are not just rounded,
    /// near the point for a local claim and else over the whole domain.
    pub(super) fn lost(
        &self,
        original: &Poly,
        graph: &Poly,
        p: &Problem,
        near: Option<&[f64]>,
        budget: &mut usize,
    ) -> Option<f64> {
        let domain = Domain {
            p,
            point: near.filter(|_| !self.elided_power),
            reach: WIDE,
            lost_only: true,
            constant: true,
            repeated: self.repeated.as_ref(),
            values: BTreeMap::new(),
        };
        domain.bound(self, original, graph, budget)
    }

    pub(super) fn agrees(
        &self,
        original: &Poly,
        graph: &Poly,
        p: &Problem,
        x: &[f64],
        limits: Limits,
        budget: &mut usize,
    ) -> Option<bool> {
        if self.changes.is_empty() && original.identical(graph) {
            return Some(true);
        }
        for lost_only in [true, false] {
            let point = (limits.local && !lost_only && !self.elided_power).then_some(x);
            let limit = if lost_only || self.elided_power {
                limits.lost
            } else {
                limits.rounded
            };
            // At x=0.9 the wide box already contains the pole of log(1-x).
            // A local claim needs no more than some neighborhood.
            let mut boxes = if point.is_some() {
                [WIDE, 1e-2, 1e-4].as_slice()
            } else {
                &[WIDE]
            }
            .iter();
            let agrees = loop {
                let Some(&reach) = boxes.next() else {
                    break false;
                };
                let domain = Domain {
                    p,
                    point,
                    reach,
                    lost_only,
                    constant: limits.constant,
                    repeated: self.repeated.as_ref().filter(|_| lost_only),
                    values: BTreeMap::new(),
                };
                match domain.bound(self, original, graph, budget) {
                    Some(error) if error <= limit => break true,
                    None if boxes.len() == 0 => return None,
                    _ => {}
                }
            };
            if !agrees {
                return Some(false);
            }
        }
        Some(true)
    }
}
