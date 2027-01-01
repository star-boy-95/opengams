//! Settle disputed small LPs using sparse rational pivots. Reconstruct
//! coefficients from the source expressions before normalizing bounds.
//! Neither a rounded basis nor a finite big-M number enters this solve.
use super::{Exact, Q, decimal, small, violates};
use crate::clock::Instant;
use crate::generate::Problem;
use num_traits::{One, Signed, Zero};
use std::collections::{BTreeMap, BTreeSet};

type Line = BTreeMap<usize, Q>;
const RHS: usize = usize::MAX;

pub(crate) enum Verdict {
    Infeasible,
    /// The objective improves by `rate` for each unit of the column that
    /// moves most.
    Unbounded {
        base: Vec<Q>,
        rate: Q,
    },
    Optimal {
        point: Vec<Q>,
        duals: Vec<Q>,
    },
}

pub(crate) struct Result {
    pub verdict: Verdict,
    pub iterations: i32,
}

struct Column {
    shift: Q,
    // At most two opposite nonnegative parts per original column.
    parts: Vec<(usize, Q)>,
}

struct Row {
    terms: Line,
    source: Option<usize>,
    unit: usize,
    negated: bool,
    basic: usize,
}

struct Pivot {
    columns: Vec<Column>,
    rows: Vec<Row>,
    artificial: BTreeSet<usize>,
    count: usize,
    start: Instant,
    seconds: f64,
    iterations: i32,
}

fn read(line: &Line, j: usize) -> Q {
    line.get(&j).cloned().unwrap_or_default()
}
fn put(line: &mut Line, j: usize, v: Q) -> Option<()> {
    if !small(&v) {
        return None;
    }
    if v.is_zero() {
        line.remove(&j);
    } else {
        line.insert(j, v);
    }
    Some(())
}
fn subtract(target: &mut Line, source: &Line, factor: Q) -> Option<()> {
    if !factor.is_zero() {
        for (&j, a) in source {
            put(target, j, read(target, j) - &factor * a)?;
        }
    }
    Some(())
}

impl Pivot {
    fn new(p: &Problem, seconds: f64) -> Option<Self> {
        if !super::certificate::small_problem(p) || p.cols.is_empty() || seconds <= 0. {
            return None;
        }
        let mut this = Self {
            columns: vec![],
            rows: vec![],
            artificial: BTreeSet::new(),
            count: 0,
            start: Instant::now(),
            seconds: seconds.min(10.),
            iterations: 0,
        };
        let mut bounds = vec![];
        for v in &p.cols {
            if v.lo > v.up || v.lo == f64::INFINITY || v.up == f64::NEG_INFINITY {
                return None;
            }
            let (lo, up) = (v.lo.is_finite(), v.up.is_finite());
            let shift = decimal(if lo {
                v.lo
            } else if up {
                v.up
            } else {
                0.
            })?;
            let mut parts = vec![];
            if v.lo != v.up {
                if lo && up {
                    bounds.push((this.count, decimal(v.up)? - &shift));
                }
                parts.push((this.count, if lo || !up { Q::one() } else { -Q::one() }));
                this.count += 1;
                if !lo && !up {
                    parts.push((this.count, -Q::one()));
                    this.count += 1;
                }
            }
            this.columns.push(Column { shift, parts });
        }
        for (j, b) in bounds {
            this.push(Line::from([(j, Q::one())]), b, "l", None)?;
        }
        for (i, row) in p.rows.iter().enumerate() {
            if row.sense == "n" {
                continue;
            }
            let exact = Exact::written(row)?;
            let mut terms = Line::new();
            let mut rhs = -exact.offset;
            for (j, c) in exact.coefficients {
                let col = this.columns.get(j)?;
                rhs -= &c * &col.shift;
                for (k, a) in &col.parts {
                    put(&mut terms, *k, &c * a)?;
                }
            }
            this.push(terms, rhs, row.sense, Some(i))?;
        }
        Some(this)
    }

    fn push(&mut self, mut terms: Line, rhs: Q, sense: &str, source: Option<usize>) -> Option<()> {
        let negated = rhs.is_negative() || rhs.is_zero() && sense == "g";
        if negated {
            for v in terms.values_mut() {
                *v = -std::mem::take(v);
            }
        }
        put(&mut terms, RHS, rhs.abs())?;
        let surplus = (sense == "g") != negated;
        if sense != "e" {
            terms.insert(self.count, if surplus { -Q::one() } else { Q::one() });
            self.count += 1;
        }
        if sense == "e" || surplus {
            self.artificial.insert(self.count);
            terms.insert(self.count, Q::one());
            self.count += 1;
        }
        let unit = self.count - 1;
        self.rows.push(Row {
            terms,
            source,
            unit,
            negated,
            basic: unit,
        });
        Some(())
    }

    fn pivot(&mut self, i: usize, j: usize, cost: &mut Line) -> Option<()> {
        let (before, tail) = self.rows.split_at_mut(i);
        let (row, after) = tail.split_first_mut()?;
        let divisor = row.terms.get(&j)?.clone();
        if divisor.is_zero() {
            return None;
        }
        for v in row.terms.values_mut() {
            *v /= &divisor;
            if !small(v) {
                return None;
            }
        }
        row.basic = j;
        for other in before.iter_mut().chain(after) {
            if let Some(f) = other.terms.get(&j).cloned() {
                subtract(&mut other.terms, &row.terms, f)?;
            }
        }
        subtract(cost, &row.terms, read(cost, j))
    }

    // Some(column) describes a ray. None denotes a finite minimum.
    // The outer Option is a proof failure, including time or size limits.
    fn minimize(&mut self, cost: &mut Line, phase_two: bool) -> Option<Option<usize>> {
        let mut stalled = 0;
        loop {
            if self.start.elapsed().as_secs_f64() >= self.seconds || self.iterations >= 100_000 {
                return None;
            }
            let mut improving = cost.iter().filter(|&(&j, a)| {
                j != RHS && a.is_negative() && (!phase_two || !self.artificial.contains(&j))
            });
            let Some((&j, _)) = (if stalled >= 10 {
                improving.next()
            } else {
                improving.min_by_key(|(_, c)| *c)
            }) else {
                return Some(None);
            };
            let leaving = self
                .rows
                .iter()
                .enumerate()
                .filter_map(|(i, row)| {
                    let a = row.terms.get(&j)?;
                    a.is_positive()
                        .then(|| (read(&row.terms, RHS) / a, row.basic, i))
                })
                .min();
            let Some((step, _, i)) = leaving else {
                return Some(Some(j));
            };
            if step.is_negative() {
                return None;
            }
            stalled = if step.is_zero() { stalled + 1 } else { 0 };
            self.pivot(i, j, cost)?;
            self.iterations += 1;
        }
    }

    fn recover(&self, ray: Option<usize>) -> Vec<Q> {
        let mut basic = Line::new();
        if let Some(j) = ray {
            basic.insert(j, Q::one());
        }
        for row in &self.rows {
            basic.insert(
                row.basic,
                ray.map_or_else(|| read(&row.terms, RHS), |j| -read(&row.terms, j)),
            );
        }
        self.columns
            .iter()
            .map(|col| {
                let shift = if ray.is_none() {
                    col.shift.clone()
                } else {
                    Q::zero()
                };
                col.parts
                    .iter()
                    .fold(shift, |x, (j, c)| x + c * read(&basic, *j))
            })
            .collect()
    }

    fn optimize(&mut self, p: &Problem, maximize: bool) -> Option<Verdict> {
        if !self.artificial.is_empty() {
            let mut costs = self.artificial.iter().map(|&i| (i, Q::one())).collect();
            for r in &self.rows {
                if self.artificial.contains(&r.basic) {
                    subtract(&mut costs, &r.terms, Q::one())?;
                }
            }
            if self.minimize(&mut costs, false)?.is_some() {
                return None;
            }
            let remaining = -read(&costs, RHS);
            if remaining.is_positive() {
                return Some(Verdict::Infeasible);
            }
            if remaining.is_negative() {
                return None;
            }
            for i in 0..self.rows.len() {
                let row = &self.rows[i];
                if self.artificial.contains(&row.basic)
                    && let Some(&j) = row
                        .terms
                        .keys()
                        .find(|&&j| j != RHS && !self.artificial.contains(&j))
                {
                    self.pivot(i, j, &mut costs)?;
                }
            }
        }
        let sign = if maximize { -Q::one() } else { Q::one() };
        let mut cost: Line = self.columns[0]
            .parts
            .iter()
            .map(|(j, c)| (*j, &sign * c))
            .collect();
        for row in &self.rows {
            if let Some(f) = cost.get(&row.basic).cloned() {
                subtract(&mut cost, &row.terms, f)?;
            }
        }
        let ray = self.minimize(&mut cost, true)?;
        let point = self.recover(None);
        if !feasible(p, &point, false)? {
            return None;
        }
        if let Some(j) = ray {
            let direction = self.recover(Some(j));
            if !(&direction[0] * &sign).is_negative()
                || !feasible(p, &direction, true)?
                || !super::quadratic::original_ray(p, &point, Some(&direction))?
            {
                return None;
            }
            let gain = direction[0].abs();
            let others = direction[1..].iter().map(Signed::abs).max();
            let most = others.filter(|q| !q.is_zero());
            let rate = most.map_or_else(Q::one, |most| gain / most);
            return Some(Verdict::Unbounded { base: point, rate });
        }
        let mut duals = vec![Q::zero(); p.rows.len()];
        for row in &self.rows {
            if let Some(i) = row.source {
                let price = &sign * read(&cost, row.unit);
                duals[i] = if row.negated { price } else { -price };
            }
        }
        if !stationary(p, &point, &duals, &sign)? {
            return None;
        }
        Some(Verdict::Optimal { point, duals })
    }
}

fn feasible(p: &Problem, x: &[Q], direction: bool) -> Option<bool> {
    for (v, a) in p.cols.iter().zip(x) {
        if v.lo.is_finite()
            && if direction {
                a.is_negative()
            } else {
                a < &decimal(v.lo)?
            }
            || v.up.is_finite()
                && if direction {
                    a.is_positive()
                } else {
                    a > &decimal(v.up)?
                }
        {
            return Some(false);
        }
    }
    for r in &p.rows {
        if r.sense == "n" {
            continue;
        }
        let mut form = Exact::written(r)?;
        if direction {
            form.offset = Q::zero();
        }
        if violates(r.sense, &form.value(|j| x.get(j).cloned())?, &Q::zero()) {
            return Some(false);
        }
    }
    Some(true)
}

fn stationary(p: &Problem, x: &[Q], duals: &[Q], sign: &Q) -> Option<bool> {
    let mut residual = vec![Q::zero(); p.cols.len()];
    residual[0] = sign.clone();
    for (r, price) in p.rows.iter().zip(duals) {
        if price.is_zero() {
            continue;
        }
        let d = sign * price;
        if r.sense == "n" || r.sense == "l" && d.is_positive() || r.sense == "g" && d.is_negative()
        {
            return Some(false);
        }
        let form = Exact::written(r)?;
        if !form.value(|j| x.get(j).cloned())?.is_zero() {
            return Some(false);
        }
        for (j, c) in form.coefficients {
            *residual.get_mut(j)? -= &d * c;
        }
    }
    for ((v, a), g) in p.cols.iter().zip(x).zip(residual) {
        if g.is_positive() && (!v.lo.is_finite() || a != &decimal(v.lo)?)
            || g.is_negative() && (!v.up.is_finite() || a != &decimal(v.up)?)
        {
            return Some(false);
        }
    }
    Some(true)
}

pub(crate) fn solve(p: &Problem, maximize: bool, seconds: f64) -> Option<Result> {
    let mut pivot = Pivot::new(p, seconds)?;
    let verdict = pivot.optimize(p, maximize)?;
    Some(Result {
        verdict,
        iterations: pivot.iterations,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::algebra::Step::*;
    use crate::arithmetic::Op;
    use crate::generate::{Column, Row as Equation};
    #[test]
    fn exact_optimum_infeasibility_and_ray() {
        let mut p = Problem::default();
        p.cols.push(Column {
            name: "z".into(),
            key: vec![],
            integer: false,
            lo: f64::NEG_INFINITY,
            up: f64::INFINITY,
            initial: 0.,
        });
        p.rows.push(Equation {
            name: "limit".into(),
            key: vec![],
            line: 1,
            sense: "g",
            pair: None,
            rhs: 0.,
            level_shift: 0.,
            affine: None,
            folded: vec![],
            expression: vec![
                Number(0.1),
                Column(0),
                Binary(Op::Mul),
                Number(0.3),
                Binary(Op::Sub),
            ],
        });
        let Verdict::Optimal { point, duals } = solve(&p, false, 1.).unwrap().verdict else {
            panic!()
        };
        assert_eq!(point, [Q::from_integer(3.into())]);
        assert_eq!(duals, [Q::from_integer(10.into())]);
        assert!(matches!(
            solve(&p, true, 1.).unwrap().verdict,
            Verdict::Unbounded { .. }
        ));
        p.cols[0].up = 2.;
        assert!(matches!(
            solve(&p, false, 1.).unwrap().verdict,
            Verdict::Infeasible
        ));
        assert!(solve(&p, false, 0.).is_none());
    }
}
