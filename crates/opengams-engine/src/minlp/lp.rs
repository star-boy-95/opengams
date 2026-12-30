//! The LP proposes multipliers and a starting point. Its status and
//! objective are never proofs. Recombine exact cuts with sign-correct
//! weights, paying for every remaining slope over the whole node.
use super::cuts::{Cut, Relaxation};
use super::domain::{Empty, Span};
use super::{INF, Search, TOL};
use crate::algebra::{Affine, Step};
use crate::arithmetic::Op;
use crate::ast::Solve;
use crate::generate::{Column, Problem, Row};
use crate::linear::{self, interface::Interface};
use crate::proof::form::{Line, Terms, small};
use crate::rational::Q;
use num_traits::{One, Signed, ToPrimitive, Zero};
use std::collections::BTreeSet;

const MAX_ENTRIES: usize = 250_000;

fn valid(cut: &Cut, weight: &Q) -> bool {
    weight.is_zero() || cut.sense == "e" || (cut.sense == "l") == weight.is_positive()
}

fn end(b: Span, c: &Q) -> f64 {
    if c.is_positive() { b.lo } else { b.hi }
}

fn dual_bound(cuts: &[Cut], bounds: &[Span], sign: f64, prices: &[f64]) -> Option<f64> {
    if prices.len() != cuts.len() {
        return None;
    }
    let mut weights = Vec::with_capacity(cuts.len());
    for (cut, &dual) in cuts.iter().zip(prices) {
        let w = Q::from_float(-sign * dual)?;
        weights.push(if valid(cut, &w) { w } else { Q::zero() });
    }
    let mut level = BTreeSet::new();
    let mut usable = vec![true; cuts.len()];
    for _ in 0..20 {
        let mut sum = Line::default();
        sum.a.insert(0, Q::from_float(sign)?);
        for (cut, w) in cuts.iter().zip(&weights) {
            if !w.is_zero() {
                sum.add(&cut.line, w)?;
            }
        }
        let mut endless = false;
        for (&j, c) in &sum.a {
            if level.contains(&j) || !end(bounds[j], c).is_finite() {
                endless = true;
                level.insert(j);
            }
        }
        if !endless {
            for (&j, c) in &sum.a {
                sum.b += c * Q::from_float(end(bounds[j], c))?;
                if !small(&sum.b) {
                    return None;
                }
            }
            return Some(Span::number(&sum.b).lo);
        }

        // Even a residual of 1e-100 on a free column gives no finite
        // bound. Try to cancel it exactly by changing the multipliers,
        // preferring equations and then the largest suggested weights.
        let mut order: Vec<_> = (0..cuts.len()).filter(|&i| usable[i]).collect();
        order.sort_by(|&a, &b| {
            (cuts[a].sense != "e")
                .cmp(&(cuts[b].sense != "e"))
                .then_with(|| weights[b].abs().cmp(&weights[a].abs()))
        });
        if level.len().saturating_mul(order.len()) > 1_000_000 {
            return None;
        }
        let equations = level
            .iter()
            .map(|j| {
                let terms: Terms = order
                    .iter()
                    .enumerate()
                    .filter_map(|(k, &i)| Some((k, cuts[i].line.a.get(j)?.clone())))
                    .collect();
                (terms, -sum.a.get(j).cloned().unwrap_or_default())
            })
            .collect();
        let delta = crate::proof::certificate::solve(equations)?;
        if delta.is_empty() {
            return None;
        }
        for (k, change) in delta {
            let i = *order.get(k)?;
            weights[i] += change;
            if !valid(&cuts[i], &weights[i]) {
                weights[i] = Q::zero();
                usable[i] = false;
            }
        }
    }
    None
}

/// Minimize a common violation. The new objective must be column zero
/// for both the built-in simplex and the HiGHS interface.
fn elastic(cuts: &[Cut], bounds: &[Span]) -> (Vec<Cut>, Vec<Span>) {
    let mut out = Vec::new();
    for cut in cuts {
        let scale = cut
            .line
            .a
            .values()
            .map(Signed::abs)
            .max()
            .unwrap_or_else(Q::one)
            .min(Q::one());
        for sense in ["l", "g"] {
            if cut.sense != "e" && cut.sense != sense {
                continue;
            }
            let mut line = Line {
                b: cut.line.b.clone(),
                a: cut
                    .line
                    .a
                    .iter()
                    .map(|(&j, c)| (j + 1, c.clone()))
                    .collect(),
            };
            line.a
                .insert(0, if sense == "l" { -&scale } else { scale.clone() });
            out.push(Cut { sense, line });
        }
    }
    let mut expanded = vec![Span { lo: 0., hi: INF }];
    expanded.extend_from_slice(bounds);
    (out, expanded)
}

/// Only this numerical model uses rounded coefficients. The exact cuts
/// remain in their original units throughout the proof.
fn model(cuts: &[Cut], bounds: &[Span], line: usize) -> Option<Problem> {
    let mut p = Problem::default();
    for &b in bounds {
        p.cols.push(Column {
            name: String::new(),
            key: vec![],
            lo: b.lo,
            up: b.hi,
            initial: b.clamp(0.),
            integer: false,
        });
    }
    for cut in cuts {
        let b = cut.line.b.to_f64()?;
        if !b.is_finite() {
            return None;
        }
        let mut a = Affine::default();
        a.constant = b;
        let mut expression = vec![Step::Number(b)];
        for (&j, c) in &cut.line.a {
            let value = c.to_f64()?;
            if !value.is_finite() {
                return None;
            }
            if value != 0. {
                a = a.add(Affine::column(j).scaled(value), false);
                expression.extend([
                    Step::Column(j),
                    Step::Number(value),
                    Step::Binary(Op::Mul),
                    Step::Binary(Op::Add),
                ]);
            }
        }
        p.rows.push(Row {
            name: String::new(),
            key: vec![],
            sense: cut.sense,
            expression,
            folded: vec![],
            affine: Some(a),
            rhs: -b,
            line,
            pair: None,
            level_shift: 0.,
        });
    }
    Some(p)
}

#[derive(Default)]
struct Proposal {
    lower: Option<f64>,
    point: Option<Vec<f64>>,
    infeasible: bool,
}

impl Search<'_> {
    fn propose(&self, cuts: &[Cut], bounds: &[Span], slack: bool) -> Proposal {
        let mut best = Proposal::default();
        let Some(mut lp) = model(cuts, bounds, self.stmt.line) else {
            return best;
        };
        let stmt = Solve {
            line: self.stmt.line,
            name: String::new(),
            kind: "lp".into(),
            objective: self.stmt.objective.clone(),
            maximize: !slack && self.stmt.maximize,
        };
        let sign = if stmt.maximize { -1. } else { 1. };
        for highs in [true, false] {
            if self.remaining() == 0. {
                break;
            }
            lp.options.insert("reslim".into(), self.remaining());
            let trial = if highs {
                if !opengams_native::HAS_HIGHS {
                    continue;
                }
                linear::raw(&lp, &stmt, Interface::Highs)
            } else {
                linear::simplex::search(&lp, &stmt)
            };
            let Ok(result) = trial else { continue };
            if result.model_status == 4 {
                best.infeasible = true;
            }
            if result.model_status != 1
                || result.primal.len() != bounds.len()
                || !result.primal.iter().all(|v| v.is_finite())
            {
                continue;
            }
            let value = sign * result.primal[0];
            let lower = dual_bound(cuts, bounds, sign, &result.duals);
            if best.point.is_none() || lower > best.lower {
                best.lower = lower;
                best.point = Some(result.primal);
            }
            if lower.is_some_and(|v| v >= value - TOL * value.abs().max(1.)) {
                break;
            }
        }
        best
    }

    fn add_cuts(&self, cuts: &mut Vec<Cut>, bounds: &[Span], at: &[f64]) {
        let mut relaxation = Relaxation::new(bounds, at);
        let first = cuts.is_empty();
        for (r, form) in self.p.rows.iter().zip(&self.forms) {
            if let Some(form) = form {
                relaxation.add(cuts, form, r.sense, first);
            }
        }
    }

    fn surrounding_cuts(&self, cuts: &mut Vec<Cut>, bounds: &[Span], start: &[f64]) {
        // At an approximate minimum a single tangent can slope towards
        // infinity. Include tangents to both sides of that point.
        let mut moved = start.to_vec();
        let mut used = 0;
        for (j, b) in bounds.iter().enumerate() {
            if b.lo.is_finite() && b.hi.is_finite() {
                continue;
            }
            if !self.forms.iter().flatten().any(|f| f.nonlinear_in(j)) {
                continue;
            }
            for step in [1., -1.] {
                moved[j] = b.clamp(start[j] + step * start[j].abs().max(1.));
                self.add_cuts(cuts, bounds, &moved);
            }
            moved[j] = start[j];
            used += 1;
            if used == 20 || self.remaining() == 0. || too_large(cuts) {
                break;
            }
        }
    }

    pub(super) fn linear_bound(
        &self,
        bounds: &[Span],
        start: &[f64],
        estimate: f64,
        rounds: usize,
    ) -> std::result::Result<(f64, Option<Vec<f64>>), Empty> {
        let mut lower = if self.sign > 0. {
            bounds[0].lo
        } else {
            -bounds[0].hi
        };
        let incumbent = self.best.as_ref().map_or(INF, |best| best.value);
        let mut target = if estimate == -INF {
            incumbent
        } else {
            estimate.min(incumbent)
        };
        target -= if self.enough(target) {
            (1e-3 * TOL * self.scale()).min(self.allowance(incumbent))
        } else if incumbent.is_finite() {
            // Tangents have to come closer than the gap of a proof.
            0.5 * self.proven(incumbent)
        } else {
            TOL * self.scale()
        };
        // What the linear programs alone reach.
        let mut reached = -INF;
        let mut cuts = Vec::new();
        let mut point = start.to_vec();
        let mut other = None;
        let mut slack = estimate == INF;
        for round in 0..rounds {
            let enough = if round == 0 { incumbent } else { target };
            if self.remaining() == 0. || lower >= enough || round > 0 && self.enough(lower) {
                break;
            }
            if round == 1 {
                self.surrounding_cuts(&mut cuts, bounds, start);
            }
            self.add_cuts(&mut cuts, bounds, &point);
            if cuts.is_empty() || too_large(&cuts) {
                break;
            }
            if slack && self.best.is_some() && self.definition.is_some() {
                // The incumbent cutoff alone may make the LP
                // infeasible. Relaxing the objective bound can
                // give a direct lower bound on the same cuts.
                let mut wider = bounds.to_vec();
                if self.sign > 0. {
                    wider[0].hi = INF;
                } else {
                    wider[0].lo = -INF;
                }
                let direct = self.propose(&cuts, &wider, false);
                if let Some(v) = direct.lower {
                    lower = lower.max(v);
                    if self.enough(lower) {
                        break;
                    }
                }
            }
            let proposed = if slack {
                let (relaxed, widened) = elastic(&cuts, bounds);
                self.propose(&relaxed, &widened, true)
            } else {
                self.propose(&cuts, bounds, false)
            };
            if slack && proposed.lower.is_some_and(|v| v > TOL) {
                return Err(Empty);
            }
            let Some(mut candidate) = proposed.point else {
                if proposed.infeasible && !slack {
                    slack = true;
                } else if round > 0 {
                    break;
                }
                continue;
            };
            if slack {
                candidate.remove(0);
            } else if let Some(v) = proposed.lower {
                let stalled = round > 3 && v - reached < 0.05 * (target - reached);
                if stalled {
                    other = Some(candidate);
                    break;
                }
                reached = reached.max(v);
                lower = lower.max(v);
            }
            for (j, &v) in candidate.iter().enumerate() {
                let b = bounds[j];
                let reach = 1000. * (1. + start[j].abs());
                point[j] = if b.lo.is_finite() && b.hi.is_finite() {
                    v
                } else {
                    v.max(start[j] - reach).min(start[j] + reach)
                };
            }
            other = Some(candidate);
        }
        if other.is_none() {
            lower = lower.max(self.bound(bounds));
        }
        if self.best.is_some() && self.is_fixed(bounds) && !self.enough(lower) {
            // The incumbent may use the tolerance. That is no contradiction.
            lower = lower.max(self.exact_bound(bounds).min(incumbent));
        }
        Ok((lower, other))
    }

    pub(super) fn integer_start(&self, bounds: &[Span], point: &[f64]) -> Option<Vec<f64>> {
        if !opengams_native::HAS_HIGHS {
            return None;
        }
        let mut cuts = Vec::new();
        self.add_cuts(&mut cuts, bounds, point);
        if cuts.is_empty() || too_large(&cuts) {
            return None;
        }
        let mut mip = model(&cuts, bounds, self.stmt.line)?;
        for &j in &self.integers {
            mip.cols[j].integer = true;
        }
        mip.options.insert("reslim".into(), 0.2 * self.remaining());
        mip.options.insert("nodlim".into(), 500.);
        mip.options.insert("optcr".into(), 0.05);
        let result = linear::raw(&mip, self.stmt, Interface::Highs).ok()?;
        (matches!(result.model_status, 1 | 8)
            && result.primal.len() == bounds.len()
            && result.primal.iter().all(|v| v.is_finite()))
        .then_some(result.primal)
    }
}

fn too_large(cuts: &[Cut]) -> bool {
    cuts.iter().map(|c| 1 + c.line.a.len()).sum::<usize>() > MAX_ENTRIES
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::minlp::domain::ANY;

    #[test]
    fn exact_correction_distinguishes_a_tiny_unbounded_slope() {
        let q = |v: i64| Q::from_integer(v.into());
        let cuts = |slope| {
            [
                Cut {
                    sense: "l",
                    line: Line {
                        b: q(1),
                        a: Terms::from([(0, q(-1)), (1, q(3)), (2, slope)]),
                    },
                },
                Cut {
                    sense: "e",
                    line: Line {
                        b: q(0),
                        a: Terms::from([(1, q(3)), (2, q(-1))]),
                    },
                },
            ]
        };
        let bounds = [ANY; 3];
        let prices = [-1. + 1e-13, 1. + 1e-12];
        assert_eq!(dual_bound(&cuts(q(-1)), &bounds, 1., &prices), Some(1.));
        let tiny = q(-1) - q(10).pow(-30);
        assert_eq!(dual_bound(&cuts(tiny), &bounds, 1., &prices), None);
    }

    #[test]
    fn wrong_sign_multipliers_cannot_prove_a_bound() {
        let cut = Cut {
            sense: "l",
            line: Line {
                b: -Q::one(),
                a: Terms::from([(0, Q::one())]),
            },
        };
        assert_eq!(dual_bound(&[cut], &[ANY], 1., &[1.]), None);
    }
}
