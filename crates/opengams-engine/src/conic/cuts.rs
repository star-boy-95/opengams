//! A convex function lies above each of its tangents. With tangents in
//! place of the curved rows a linear model bounds the objective, or shows
//! that no point exists, and the exact proofs for linear models apply.
use super::quadratic::Poly;
use super::{Clock, Model};
use crate::algebra::Affine;
use crate::ast::Solve;
use crate::generate::{Column, Problem};
use crate::proof::decimal;
use crate::rational::Q;
use crate::results::Solution;
use num_traits::{Signed, ToPrimitive, Zero};

/// Column 0 holds the objective, column j+1 the column j of the model.
struct Relaxation<'a> {
    m: &'a Model<'a>,
    s: Solve,
    trial: Problem,
    clock: &'a Clock,
}

/// A few digits keep the coefficients of a tangent exact in binary64.
fn rounded(x: f64, digits: usize) -> f64 {
    let text = if x.abs() < 1. {
        format!("{x:.digits$}")
    } else {
        format!("{x:.digits$e}")
    };
    text.parse().unwrap_or(x)
}

impl<'a> Relaxation<'a> {
    fn new(m: &'a Model, s: &Solve, clock: &'a Clock) -> Option<Self> {
        if m.bounds.len() > 200 || m.constraints.len() > 200 {
            return None;
        }
        let column = |lo, up| Column {
            lo,
            up,
            ..Column::default()
        };
        let mut trial = Problem {
            cols: vec![column(f64::NEG_INFINITY, f64::INFINITY)],
            ..Problem::default()
        };
        for &(lo, up) in &m.bounds {
            // The rows have the value of a fixed column already.
            trial.cols.push(if lo == up {
                column(0., 0.)
            } else {
                column(lo, up)
            });
        }
        for (name, value) in [("optca", 0.), ("optcr", 1e-9)] {
            trial.options.insert(name.into(), value);
        }
        let mut out = Self {
            m,
            s: Solve {
                kind: "lp".into(),
                maximize: false,
                ..s.clone()
            },
            trial,
            clock,
        };
        for c in &m.constraints {
            if !c.poly.quadratic.is_empty() {
                continue;
            }
            out.add(&c.poly, false)?;
            if c.equality {
                out.add(&c.poly.clone().scaled(&-Q::from_integer(1.into())), false)?;
            }
        }
        Some(out)
    }

    /// Add q <= 0 for a linear q, or q <= t for the objective column t.
    /// Coefficients without an exact float are weakened over the bounds.
    fn add(&mut self, q: &Poly, objective: bool) -> Option<()> {
        let mut constant = q.constant.clone();
        let mut row = Affine::default();
        for (&j, c) in &q.linear {
            let near = c.to_f64().filter(|v| v.is_finite())?;
            let error = c - decimal(near)?;
            if !error.is_zero() {
                // error*x is smallest at one end of the column.
                let (lo, up) = self.m.bounds[j];
                let end = if error.is_positive() { lo } else { up };
                constant += &error * decimal(end)?;
            }
            row = row.add(Affine::column(j + 1).scaled(near), false);
        }
        let near = constant.to_f64().filter(|v| v.is_finite())?;
        row.constant = if decimal(near)? > constant {
            near.next_down()
        } else {
            near
        };
        if objective {
            row = row.add(Affine::column(0), true);
        }
        let template = self.m.p.rows.first()?;
        self.trial.rows.push(template.replaced("l", row));
        Some(())
    }

    /// The tangent at a point close to the given one.
    fn tangent(&mut self, q: &Poly, x: &[f64], objective: bool) -> Option<()> {
        for digits in [7, 4, 2] {
            let at: Vec<_> = x
                .iter()
                .map(|&v| decimal(rounded(v, digits)))
                .collect::<Option<_>>()?;
            let mut line = Poly {
                constant: q.constant.clone(),
                linear: q.linear.clone(),
                ..Poly::default()
            };
            for (&[i, j], c) in &q.quadratic {
                // x*y is a*y + b*x - a*b at (a, b), up to the curvature.
                line.constant -= c * &at[i] * &at[j];
                *line.linear.entry(i).or_default() += c * &at[j];
                *line.linear.entry(j).or_default() += c * &at[i];
            }
            line.linear.retain(|_, c| !c.is_zero());
            if self.add(&line, objective).is_some() {
                return Some(());
            }
        }
        None
    }

    /// Solve with a proof. A box around the origin limits open columns.
    fn solve(&self, boxed: bool) -> Option<Solution> {
        let left = self.clock.left().min(5.);
        if left <= 0. {
            return None;
        }
        let mut trial = self.trial.clone();
        trial.options.insert("reslim".into(), left);
        if boxed {
            for v in &mut trial.cols[1..] {
                let end = v.lo.abs().min(v.up.abs());
                let size = 1e4 * if end.is_finite() { end.max(1.) } else { 1. };
                v.lo = v.lo.max(-size);
                v.up = v.up.min(size);
            }
        }
        crate::linear::solve(&trial, &self.s, "auto").ok()
    }

    /// Tangents of the violated curved rows, and whether there was one.
    fn separate(&mut self, x: &[f64], every: bool) -> Option<bool> {
        let mut found = false;
        for c in &self.m.constraints {
            if !c.poly.quadratic.is_empty() && (every || c.poly.value(x)?.is_positive()) {
                self.tangent(&c.poly, x, false)?;
                found = true;
            }
        }
        Some(found)
    }
}

const ROUNDS: usize = 40;

impl Model<'_> {
    /// Whether tangents leave no point at all.
    pub(super) fn excluded(&self, s: &Solve, clock: &Clock) -> Option<bool> {
        let mut linear = Relaxation::new(self, s, clock)?;
        linear.add(&Poly::default(), true)?;
        for _ in 0..ROUNDS {
            let mut found = linear.solve(false)?;
            if found.model_status == 4 {
                return Some(true);
            }
            if found.primal.is_empty() {
                found = linear.solve(true)?;
            }
            let x = found.primal.get(1..).filter(|x| !x.is_empty())?;
            if !linear.separate(x, false)? {
                return Some(false);
            }
        }
        None
    }

    /// Whether no point is better than this one by more than the gap.
    pub(super) fn unbeaten(&self, x: &[f64], gap: f64, s: &Solve, clock: &Clock) -> Option<bool> {
        let mut linear = Relaxation::new(self, s, clock)?;
        let goal = self.sign * x[0] - gap;
        linear.tangent(&self.objective, x, true)?;
        linear.separate(x, true)?;
        for _ in 0..ROUNDS {
            let found = linear.solve(false)?;
            if found.model_status == 1 && found.objective? >= goal {
                return Some(true);
            }
            let found = if found.primal.is_empty() {
                linear.solve(true)?
            } else {
                found
            };
            let far = found.primal.get(1..).filter(|x| !x.is_empty())?;
            let middle: Vec<_> = far.iter().zip(x).map(|(a, b)| (a + b) * 0.5).collect();
            for point in [far, &middle] {
                if !self.objective.quadratic.is_empty() {
                    linear.tangent(&self.objective, point, true)?;
                }
                linear.separate(point, false)?;
            }
        }
        None
    }
}
