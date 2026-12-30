//! Choose units for balances where the ordinary absolute feasibility
//! tolerance can be as large as the entire quantity being allocated.
use super::descent::centered;
use super::{
    Model, Problem, Row, TOL, maximum, objective::linear_term, stationarity::all_slopes, sum,
};
use crate::algebra::{Step, activity};
use crate::arithmetic::Op;
use crate::generate::residual::{Evaluation, ulp};
use std::borrow::Cow;
use std::collections::BTreeMap;

pub(crate) type Sizes = BTreeMap<usize, f64>;

/// Reporting may collect offsets through multiplication and division.
/// The solver only centers direct addends, exactly as centered() does.
pub(super) fn solver_shift(r: &Row) -> Option<f64> {
    if r.affine.is_some() {
        Some(r.level_shift)
    } else {
        activity::shift(&r.folded, r.rhs, r.line).ok()
    }
}

pub(super) fn nearby_slopes(
    p: &Problem,
    r: &Row,
    x: &[f64],
    mut step: f64,
) -> BTreeMap<usize, f64> {
    while step > f64::EPSILON {
        for d in [step, -step] {
            let y = x
                .iter()
                .zip(&p.cols)
                .enumerate()
                .map(|(j, (&a, v))| {
                    let b = a + d * (1. + (0.618 * j as f64).fract()) * a.abs().max(1.);
                    b.max(v.lo).min(v.up)
                })
                .collect::<Vec<_>>();
            if y != x
                && let Some(g) = all_slopes(r, &y)
            {
                return g.into_owned();
            }
        }
        step *= 0.1;
    }
    BTreeMap::new()
}

impl Model<'_> {
    fn demand(&self, r: &Row) -> Option<f64> {
        let terms = self
            .p
            .cols
            .iter()
            .enumerate()
            .filter(|(_, v)| v.lo == v.up)
            .filter_map(|(j, v)| {
                let a = match &r.affine {
                    Some(a) => *a.terms.get(&j)?,
                    None => linear_term(&r.folded, j)?,
                };
                Some(-a * v.lo)
            });
        Some(sum(std::iter::once(r.rhs - solver_shift(r)?).chain(terms)).abs())
    }

    pub(super) fn balance_units(&self, x: &[f64], duals: &[f64]) -> Option<Sizes> {
        let mut sizes = Sizes::new();
        let mut pending = self
            .constraints
            .iter()
            .map(|c| Some((c, self.demand(c.row)?)))
            .collect::<Option<Vec<_>>>()?;
        let small = TOL.sqrt();
        while !pending.is_empty() {
            let before = sizes.len();
            let mut linked = Vec::new();
            for (c, mut demand) in pending {
                let row = c.row;
                if demand >= small {
                    continue;
                }
                if demand == 0. {
                    if !sizes.is_empty() {
                        let grad = all_slopes(row, x)?;
                        if grad.contains_key(&0) {
                            continue;
                        }
                        demand =
                            maximum(grad.iter().filter_map(|(j, a)| sizes.get(j).map(|v| v * a)));
                    }
                    if demand == 0. {
                        linked.push((c, demand));
                        continue;
                    }
                }
                let at = row.evaluate(x)?;
                if at.gradient.contains_key(&0)
                    || !c.equality() && -c.sign * at.value > 1e-4 * demand && duals[c.index] == 0.
                {
                    continue;
                }
                let mut slopes = at.gradient;
                if row.affine.is_none()
                    && !slopes.keys().any(|&j| {
                        let v = &self.p.cols[j];
                        v.lo < v.up && !sizes.contains_key(&j)
                    })
                {
                    slopes = std::borrow::Cow::Owned(nearby_slopes(self.p, row, x, demand));
                }
                for (&j, &g) in slopes.iter() {
                    let size = demand / g.abs();
                    if g != 0. && size > 0. && x[j].abs() < small {
                        if !size.is_finite() {
                            return None;
                        }
                        let entry = sizes.entry(j).or_default();
                        *entry = entry.max(size);
                    }
                }
            }
            if sizes.len() == before {
                break;
            }
            pending = linked;
        }
        Some(sizes)
    }
}

/// A conversion is common to every occurrence of its column. Sum the
/// adjoints in physical units first. Applying the conversion separately
/// on each path loses digits in the projected gradient at a balance.
pub(super) struct Coordinates<'a> {
    units: &'a Sizes,
    original: &'a Problem,
    objective: Vec<Step>,
}

pub(super) struct Point<'a> {
    pub x: &'a [f64],
    physical: Option<(&'a Coordinates<'a>, Vec<f64>)>,
}

impl<'a> Point<'a> {
    pub(super) fn new(x: &'a [f64], coords: Option<&'a Coordinates<'_>>) -> Self {
        let physical = coords.map(|c| {
            let mut y = x.to_vec();
            for (&j, &scale) in c.units {
                y[j] *= scale;
            }
            (c, y)
        });
        Self { x, physical }
    }

    fn nonlinear(&self, ops: &[Step], line: usize) -> Option<Evaluation<'static>> {
        let y = self.physical.as_ref().map_or(self.x, |(_, y)| y.as_slice());
        let (value, mut grad) = activity::gradient(ops, y, line).ok()?;
        if let Some((c, _)) = &self.physical {
            for (j, a) in &mut grad {
                if let Some(scale) = c.units.get(j) {
                    *a *= scale;
                }
                if !a.is_finite() {
                    return None;
                }
            }
        }
        grad.retain(|_, a| a.abs() > 1e-18);
        Some(Evaluation {
            value,
            gradient: Cow::Owned(grad),
        })
    }

    pub(super) fn row<'r>(&self, i: usize, row: &'r Row) -> Option<Evaluation<'r>> {
        if let Some((c, _)) = &self.physical
            && row.affine.is_none()
        {
            self.nonlinear(&c.original.rows[i].folded, row.line)
        } else {
            row.evaluate(self.x)
        }
    }

    pub(super) fn objective(&self, rest: &[Step], line: usize) -> Option<Evaluation<'static>> {
        let ops = self.physical.as_ref().map_or(rest, |(c, _)| &c.objective);
        self.nonlinear(ops, line)
    }
}

pub(super) enum Scale {
    Original,
    Start,
    /// Assess the initial and returned points in the same units.
    AfterSolve,
}

/// A retry has its own search coordinates. Discard its prices and fit
/// fresh ones after restoring the original variables.
pub(super) struct Retry {
    pub p: Problem,
    units: Sizes,
    factor: f64,
    shift: f64,
}

fn scale_columns(ops: &[Step], units: &Sizes) -> Vec<Step> {
    let mut result = Vec::with_capacity(ops.len());
    for &op in ops {
        if let Step::Column(j) = op
            && let Some(&size) = units.get(&j)
        {
            result.extend([Step::Number(size), op, Step::Binary(Op::Mul)]);
        } else {
            result.push(op);
        }
    }
    result
}

/// Write every column as its unit times a new one, starting at `start`.
/// The rows keep their values and therefore their marginals.
pub(crate) fn change_units(p: &mut Problem, start: &[f64], units: &Sizes) -> Option<()> {
    for (j, v) in p.cols.iter_mut().enumerate() {
        let unit = units.get(&j).copied().unwrap_or(1.);
        v.initial = start[j] / unit;
        v.lo /= unit;
        v.up /= unit;
        if !v.initial.is_finite() || !(unit > 0. && unit.is_finite()) {
            return None;
        }
    }
    if units.is_empty() {
        return Some(());
    }
    for r in &mut p.rows {
        r.expression = scale_columns(&r.expression, units);
        if let Some(a) = &mut r.affine {
            for (j, g) in &mut a.terms {
                if let Some(v) = units.get(j) {
                    *g *= v;
                }
            }
        } else {
            r.folded = scale_columns(&r.folded, units);
        }
    }
    Some(())
}

/// The first `skip` columns keep their unit. That is one for a model
/// with an objective and none for a square system.
pub(crate) fn large_units(p: &Problem, x: &[f64], skip: usize) -> Sizes {
    p.cols
        .iter()
        .enumerate()
        .skip(skip)
        .filter_map(|(j, v)| {
            let size = x[j].abs().max(v.initial.abs());
            (size > 100. && size.is_finite()).then_some((j, size))
        })
        .collect()
}

fn objective_size(p: &Problem, row: usize, coef: f64, trial: Option<&[f64]>) -> f64 {
    let r = &p.rows[row];
    let initial = p.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
    let x = trial.unwrap_or(&initial);
    let near = p
        .cols
        .iter()
        .zip(x)
        .map(|(v, &a)| (a + 0.01 * a.abs().max(1.)).max(v.lo).min(v.up))
        .collect::<Vec<_>>();
    let mut size = 0_f64;
    for (i, point) in [initial.as_slice(), x, &near].into_iter().enumerate() {
        let grad = match all_slopes(r, point) {
            Some(g) => g,
            None if i == 2 && size > 0. && size < 1e-2 => {
                std::borrow::Cow::Owned(nearby_slopes(p, r, x, 0.01))
            }
            None => continue,
        };
        for (&j, &a) in grad.iter() {
            let col = &p.cols[j];
            if j != 0 && col.lo < col.up {
                size = size.max((a / coef).abs() * point[j].abs().max(1.));
            }
        }
    }
    size
}

fn objective_factor(p: &Problem, row: usize, coef: f64, trial: Option<&[f64]>) -> f64 {
    let size = objective_size(p, row, coef, trial);
    if size > 1e-100 && size < 1e-2 {
        1. / size
    } else {
        1.
    }
}

/// A change of objective units shared by the independent verifier and
/// the direct solver. A bounded objective can be rescaled but must not
/// be eliminated from a bound-constrained search.
#[derive(Clone, Copy)]
pub(crate) struct ObjectiveScale {
    pub row: usize,
    pub factor: f64,
    coef: f64,
}

pub(crate) enum ObjectiveUnits {
    Ordinary,
    Small(ObjectiveScale),
    // Scaling by the inverse slope here would magnify noise in
    // constants and can overflow well before it reveals a change.
    Plateau,
}

impl ObjectiveScale {
    pub fn detect(p: &Problem, x: &[f64]) -> ObjectiveUnits {
        let Some(objective) = super::Objective::eliminate(p, false) else {
            return ObjectiveUnits::Ordinary;
        };
        let Some(row) = objective.row else {
            return ObjectiveUnits::Ordinary;
        };
        let coef = objective.coefficient;
        let size = objective_size(p, row, coef, Some(x));
        if size > 0. && size <= 1e-100 && p.cols.len() <= 16 && p.rows.len() <= 500 {
            ObjectiveUnits::Plateau
        } else if size > 1e-100 && size < 1e-2 {
            ObjectiveUnits::Small(Self {
                row,
                coef,
                factor: 1. / size,
            })
        } else {
            ObjectiveUnits::Ordinary
        }
    }

    pub fn apply(self, p: &mut Problem) {
        let Self { row, coef, factor } = self;
        let r = &mut p.rows[row];
        p.cols[0].lo *= factor;
        p.cols[0].up *= factor;
        // The new coordinate is factor * z. Transform both the
        // original tree and the actual objective used in the search.
        p.cols[0].initial *= factor;
        let mut written = vec![Step::Number(factor)];
        for &step in &r.expression {
            written.push(step);
            if step == Step::Column(0) {
                written.extend([Step::Number(factor), Step::Binary(Op::Div)]);
            }
        }
        written.push(Step::Binary(Op::Mul));
        r.expression = written;
        if let Some(a) = &mut r.affine {
            for (&j, g) in &mut a.terms {
                if j != 0 {
                    *g *= factor;
                }
            }
            r.rhs *= factor;
            a.constant = -r.rhs;
        } else {
            let mut folded = vec![Step::Number(factor)];
            folded.extend(r.folded.iter().map(|&s| {
                if s == Step::Column(0) {
                    Step::Number(0.)
                } else {
                    s
                }
            }));
            folded.extend([
                Step::Binary(Op::Mul),
                Step::Number(coef),
                Step::Column(0),
                Step::Binary(Op::Mul),
                Step::Binary(Op::Add),
            ]);
            r.folded = folded;
        }
    }
}

impl Retry {
    pub(super) fn new(
        model: &Model<'_>,
        start: &[f64],
        units: Sizes,
        scale: Scale,
    ) -> Option<Self> {
        let mut p = model.p.clone();
        let row = model.obj.row?;
        let coef = model.obj.coefficient;
        change_units(&mut p, start, &units)?;
        let factor = match scale {
            Scale::Original => 1.,
            Scale::Start => objective_factor(&p, row, coef, None),
            Scale::AfterSolve if units.is_empty() => {
                // A power of two at least as large as the desired scale
                // keeps binary coefficients exact when the independent
                // solver collects an outer product into an inner sum.
                let k = objective_factor(model.p, row, coef, Some(start));
                if p.rows[row].affine.is_some() {
                    k
                } else {
                    let lower = f64::from_bits(k.to_bits() & (0x7ff_u64 << 52));
                    if lower < k { lower * 2. } else { lower }
                }
            }
            Scale::AfterSolve => return None,
        };
        if factor != 1. {
            ObjectiveScale { row, coef, factor }.apply(&mut p);
        }
        let r = &mut p.rows[row];
        let mut shift = 0.;
        let offset = solver_shift(r)? - r.rhs;
        if r.affine.is_none() && ulp(offset) > TOL {
            shift = offset / coef;
            r.folded = centered(&r.folded)?;
            r.expression = centered(&r.expression)?;
            r.rhs = 0.;
            r.level_shift = 0.;
        }
        Some(Self {
            p,
            units,
            factor,
            shift,
        })
    }

    pub(super) fn solver<'a>(&'a self, original: &'a Model<'_>) -> Option<Model<'a>> {
        let mut m = Model::new(&self.p, original.sign < 0.);
        if !self.units.is_empty() {
            let mut objective = original.obj.rest.clone();
            if self.factor != 1. && !objective.is_empty() {
                objective.insert(0, Step::Number(self.factor));
                objective.push(Step::Binary(Op::Mul));
            }
            if self.shift != 0. {
                objective = centered(&objective)?;
            }
            m.coords = Some(Coordinates {
                units: &self.units,
                original: original.p,
                objective,
            });
        }
        Some(m)
    }

    pub(super) fn scaled(&self) -> bool {
        self.factor != 1.
    }

    pub(super) fn restore(&self, mut x: Vec<f64>) -> Option<Vec<f64>> {
        x[0] = (x[0] - self.shift) / self.factor;
        for (&j, &unit) in &self.units {
            x[j] *= unit;
        }
        x.iter().all(|v| v.is_finite()).then_some(x)
    }
}
