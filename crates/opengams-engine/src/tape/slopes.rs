//! Outward bounds of the first derivatives over a box, by a reverse
//! sweep in interval arithmetic. They hold for every point of the box,
//! and so for the mean slopes between any two of them.
use super::enclosure::{Range, apply};
use super::{Program, compile::Action, kernel::Kernel};
use opengams_native::precise::{Binary as B, Unary as U};
use std::collections::BTreeMap;

/// The partial derivatives of an operation with the value v. None if it
/// is not smooth, not defined on the whole box, or rare in such rows.
fn partials(k: Kernel, x: &Range, y: Option<&Range>, v: &Range) -> Option<[Option<Range>; 2]> {
    use Kernel::*;
    let n = Range::number;
    let over = |c: Range, x: &Range| c.binary(B::Div, x);
    let first = match k {
        Mul => return Some([Some(y?.scale(1.)?), Some(x.scale(1.)?)]),
        Div => {
            let y = y?;
            return Some([Some(over(n(1.)?, y)?), Some(over(v.neg()?, y)?)]);
        }
        Pow => {
            let y = y?;
            let slope = x.binary(B::Pow, &y.binary(B::Sub, &n(1.)?)?)?;
            let log = x.increasing(U::Log)?;
            return Some([
                Some(y.binary(B::Mul, &slope)?),
                Some(v.binary(B::Mul, &log)?),
            ]);
        }
        Square => x.scale(2.)?,
        FixedPow(p) => x
            .binary(B::Pow, &n(p)?.binary(B::Sub, &n(1.)?)?)?
            .scale(p)?,
        Sqrt => over(n(0.5)?, v)?,
        Exp => v.scale(1.)?,
        Log => over(n(1.)?, x)?,
        Log2 | Log10 => {
            let base = n(if k == Log2 { 2. } else { 10. })?.increasing(U::Log)?;
            over(n(1.)?, &base.binary(B::Mul, x)?)?
        }
        _ => return None,
    };
    Some([Some(first), None])
}

impl Program {
    /// Bounds in the order of the Jacobian, for the rows wanted. The
    /// others get zeros.
    pub(crate) fn slope_bounds(
        &self,
        lower: &[f64],
        upper: &[f64],
        wanted: &[bool],
    ) -> Option<Vec<[f64; 2]>> {
        let pattern = self.jacobian_pattern();
        let inputs = lower.len();
        let mut result = vec![[0.; 2]; pattern.len()];
        let mut place = BTreeMap::new();
        for (k, &[i, j]) in pattern.iter().enumerate() {
            place.insert((i as usize, j as usize), k);
        }
        let mut start = inputs;
        for (i, &root) in self.topology.roots.iter().enumerate() {
            let end = if root < inputs { start } else { root + 1 };
            let actions = self.actions.get(start..end)?;
            if *wanted.get(i)? {
                for (j, slope) in self.row_slopes(actions, start, root, lower, upper)? {
                    // A column outside the pattern has no slope anywhere.
                    result[*place.get(&(i, j))?] = slope.ends()?;
                }
            }
            start = end;
        }
        Some(result)
    }

    /// Exact 448-bit interval slopes at a single point for the rows wanted,
    /// keeping `Range` precision before any rounding to binary64.
    pub(crate) fn point_row_slopes(
        &self,
        x: &[f64],
        wanted: &[bool],
    ) -> Vec<Option<BTreeMap<usize, Range>>> {
        let inputs = x.len();
        let mut out = Vec::with_capacity(self.topology.roots.len());
        let mut start = inputs;
        for (i, &root) in self.topology.roots.iter().enumerate() {
            let end = if root < inputs { start } else { root + 1 };
            let slopes = if wanted.get(i).copied().unwrap_or(false) {
                self.actions
                    .get(start..end)
                    .and_then(|actions| self.row_slopes(actions, start, root, x, x))
            } else {
                None
            };
            out.push(slopes);
            start = end;
        }
        out
    }

    fn row_slopes(
        &self,
        actions: &[Action],
        start: usize,
        root: usize,
        lower: &[f64],
        upper: &[f64],
    ) -> Option<BTreeMap<usize, Range>> {
        let mut values: BTreeMap<usize, Range> = BTreeMap::new();
        let input = |j: usize| Some(Range::number(lower[j])?.hull(Range::number(upper[j])?));
        for (k, action) in actions.iter().enumerate() {
            let own;
            let needed = match *action {
                Action::Sum { start, end, .. } => self.terms.get(start..end)?,
                Action::Apply(_, a, b) => {
                    own = [(a, 1.), (b.unwrap_or(a), 1.)];
                    &own
                }
                _ => &[],
            };
            for &(j, _) in needed {
                if j < lower.len() && !values.contains_key(&j) {
                    values.insert(j, input(j)?);
                }
            }
            let value = match *action {
                Action::Input => return None,
                Action::Constant(c) => Range::number(c)?,
                Action::Sum { constant, .. } => {
                    let mut sum = Range::number(constant)?;
                    for &(j, c) in needed {
                        sum = sum.binary(B::Add, &values.get(&j)?.scale(c)?)?;
                    }
                    sum
                }
                Action::Apply(op, a, b) => {
                    let y = match b {
                        Some(j) => Some(values.get(&j)?),
                        None => None,
                    };
                    apply(op, values.get(&a)?, y)?
                }
            };
            values.insert(start + k, value);
        }
        let mut slopes = BTreeMap::from([(root, Range::number(1.)?)]);
        let add = |slopes: &mut BTreeMap<usize, Range>, j, more: Range| {
            let total = match slopes.remove(&j) {
                Some(old) => old.binary(B::Add, &more)?,
                None => more,
            };
            slopes.insert(j, total);
            Some(())
        };
        for (k, action) in actions.iter().enumerate().rev() {
            let Some(outer) = slopes.remove(&(start + k)) else {
                continue;
            };
            match *action {
                Action::Sum { start, end, .. } => {
                    for &(j, c) in &self.terms[start..end] {
                        add(&mut slopes, j, outer.scale(c)?)?;
                    }
                }
                Action::Apply(op, a, b) => {
                    let y = b.and_then(|j| values.get(&j));
                    let [first, second] =
                        partials(op, values.get(&a)?, y, values.get(&(start + k))?)?;
                    add(&mut slopes, a, outer.binary(B::Mul, &first?)?)?;
                    if let (Some(j), Some(d)) = (b, second) {
                        add(&mut slopes, j, outer.binary(B::Mul, &d)?)?;
                    }
                }
                _ => {}
            }
        }
        Some(slopes)
    }
}

#[cfg(test)]
mod tests {
    use super::super::Builder;
    use super::super::Step::*;
    use crate::arithmetic::Op;

    #[test]
    fn the_bounds_hold_the_slopes_of_the_whole_box() {
        if !opengams_native::precise::available() {
            return;
        }
        let two = |op| vec![Column(0), Column(1), Binary(op)];
        let mut rows = vec![two(Op::Mul), two(Op::Div), two(Op::Pow), two(Op::Sub)];
        for f in ["sqr", "sqrt", "exp", "log", "log2", "log10"] {
            rows.push(vec![Column(0), Function(f), Column(1), Binary(Op::Mul)]);
        }
        for p in [-1.5, 0.3, 3.] {
            // The column appears twice, once inside the power.
            rows.push(vec![
                Column(0),
                Column(1),
                Binary(Op::Add),
                Number(p),
                Binary(Op::Pow),
                Column(0),
                Binary(Op::Mul),
            ]);
        }
        let mut builder = Builder::new(2).unwrap();
        for row in &rows {
            builder.expression(row).unwrap();
        }
        let mut graph = builder.finish().unwrap();
        let (lower, upper) = ([1.9, 0.7], [2.1, 0.8]);
        let wanted = vec![true; rows.len()];
        let bounds = graph.slope_bounds(&lower, &upper, &wanted).unwrap();
        let mut slopes = vec![0.; bounds.len()];
        for x in [1.9, 1.97, 2.1] {
            for y in [0.7, 0.76, 0.8] {
                assert!(graph.jacobian(&[x, y], &mut slopes));
                for ((g, [lo, hi]), at) in slopes.iter().zip(&bounds).zip(graph.jacobian_pattern())
                {
                    let rounding = 1e-14 * g.abs();
                    assert!(lo - rounding <= *g && *g <= hi + rounding, "{at:?} {g}");
                    assert!(hi - lo < 2. * g.abs().max(1.), "{at:?} {lo} {hi}");
                }
            }
        }
        // Rows that nobody asked for are not evaluated.
        let none = graph.slope_bounds(&[-1., 0.], &[1., 0.], &vec![false; rows.len()]);
        assert!(none.unwrap().iter().all(|b| *b == [0., 0.]));
        assert!(graph.slope_bounds(&[-1., 0.], &[1., 0.], &wanted).is_none());
    }

    #[test]
    fn an_operation_with_a_kink_has_no_bounds() {
        if !opengams_native::precise::available() {
            return;
        }
        for f in ["abs", "sin"] {
            let mut builder = Builder::new(1).unwrap();
            builder.expression(&[Column(0), Function(f)]).unwrap();
            let graph = builder.finish().unwrap();
            assert!(graph.slope_bounds(&[1.], &[1.], &[true]).is_none());
        }
    }
}
