//! Built-in MINLP and MIQCP search. IPOPT proposes points. Only bounds
//! derived separately from the original expressions may prune a box.
//! Keep even the weakest bound of every unresolved leaf in the final gap.
mod curves;
mod cuts;
mod domain;
mod guard;
mod lp;
mod point;

use crate::algebra::Step;
use crate::ast::Solve;
use crate::clock::Instant;
use crate::error::{Diagnostic, Result, decided};
use crate::generate::residual::ulp;
use crate::generate::{Column, Problem};
use crate::proof::form::Form;
use crate::results::Solution;
use crate::tape::Program;
use domain::{ANY, Empty, Span, ZERO};
use num_traits::ToPrimitive;
use point::{Incumbent, Local, Trial};
use std::cmp::Ordering;
use std::collections::{BTreeMap, BinaryHeap};
use std::rc::Rc;

const INF: f64 = f64::INFINITY;
const TOL: f64 = 1e-6;
/// The accuracy of a nonlinear optimum. A smaller gap is not worth closing.
const RESOLUTION: f64 = 1e-7;
const NO_BOUND: &str = "A feasible point, but neither a local optimum nor a bound of the objective \
     was found. The model may be unbounded. Give the variables bounds";

struct Definition {
    row: usize,
    factor: f64,
    offset: f64,
}

impl Definition {
    fn find(p: &Problem, forms: &[Option<Form>]) -> Option<Self> {
        let goal = p.cols.first()?;
        if goal.integer || goal.lo.is_finite() || goal.up.is_finite() {
            return None;
        }
        let mut rows = p
            .rows
            .iter()
            .enumerate()
            .filter(|(_, row)| row.expression.contains(&Step::Column(0)));
        let (row, equation) = rows.next()?;
        let form = forms[row].as_ref()?;
        if rows.next().is_some() || equation.sense != "e" || form.nonlinear_in(0) {
            return None;
        }
        let c = form.line.a.get(&0)?;
        let factor = c.to_f64()?;
        let offset = (-&form.line.b / c).to_f64()?;
        (factor.is_finite() && factor.abs() > 1e-12 && offset.is_finite()).then_some(Self {
            row,
            factor,
            offset,
        })
    }
}

struct Node {
    bound: f64,
    estimate: f64,
    order: usize,
    bounds: Vec<Span>,
    start: Rc<[f64]>,
}
impl Ord for Node {
    fn cmp(&self, other: &Self) -> Ordering {
        other
            .bound
            .total_cmp(&self.bound)
            .then_with(|| other.estimate.total_cmp(&self.estimate))
            .then_with(|| self.order.cmp(&other.order))
    }
}
impl PartialOrd for Node {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}
impl PartialEq for Node {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other).is_eq()
    }
}
impl Eq for Node {}

struct Search<'a> {
    p: &'a Problem,
    stmt: &'a Solve,
    graph: Program,
    centered: Option<Problem>,
    forms: Vec<Option<Form>>,
    definition: Option<Definition>,
    integers: Vec<usize>,
    sign: f64,
    started: Instant,
    seconds: f64,
    iterlim: i32,
    nodlim: i64,
    optca: f64,
    optcr: f64,
    nodes: i64,
    iterations: i32,
    order: usize,
    stack: Vec<Node>,
    queue: BinaryHeap<Node>,
    solved: BTreeMap<Vec<u64>, Trial>,
    best: Option<Incumbent>,
    floor: f64,
    width: f64,
    unresolved: bool,
    heuristic: bool,
}

pub(crate) fn solve(p: &Problem, stmt: &Solve) -> Result<Solution> {
    let started = Instant::now();
    if p.cols.is_empty() || stmt.objective.is_empty() {
        return Err(Diagnostic::gap(stmt.line, "missing MINLP objective"));
    }
    let option = |k: &str, default| p.options.get(k).copied().unwrap_or(default);
    let integers: Vec<_> = p
        .cols
        .iter()
        .enumerate()
        .filter_map(|(j, v)| v.integer.then_some(j))
        .collect();
    let bounds: Vec<_> = p
        .cols
        .iter()
        .map(|v| {
            if v.integer {
                Span {
                    lo: v.lo.ceil(),
                    hi: v.up.floor(),
                }
            } else {
                Span { lo: v.lo, hi: v.up }
            }
        })
        .collect();
    if bounds.iter().any(|b| b.lo > b.hi) {
        return Ok(Solution {
            solver: "minlp".into(),
            solve_status: 1,
            model_status: if integers.is_empty() { 4 } else { 10 },
            ..Solution::default()
        });
    }
    if !opengams_native::precise::available() {
        return Err(Diagnostic::missing(
            stmt.line,
            "MINLP verification needs system MPFR",
        ));
    }
    let graph = crate::nonlinear::compile(
        p.cols.len(),
        p.rows.iter().filter(|r| r.sense != "n"),
        stmt.line,
    )?;
    let mut budget = 1_000_000;
    let forms: Vec<_> = p
        .rows
        .iter()
        .map(|r| {
            if r.sense == "n" {
                None
            } else {
                Form::parse(&r.expression, &p.cols, &mut budget)
            }
        })
        .collect();
    let definition = Definition::find(p, &forms);
    let start = p
        .cols
        .iter()
        .zip(&bounds)
        .map(|(v, b)| b.clamp(v.initial))
        .collect();
    let root = Node {
        bound: -INF,
        estimate: -INF,
        order: 0,
        bounds,
        start,
    };
    Search {
        p,
        stmt,
        graph,
        centered: point::centered(p, &forms),
        forms,
        definition,
        integers,
        started,
        seconds: option("reslim", 60.),
        iterlim: option("iterlim", 100000.) as i32,
        nodlim: (option("nodlim", 10000.) as i64).max(1),
        optca: option("optca", 1e-9),
        optcr: option("optcr", 1e-6),
        sign: if stmt.maximize { -1. } else { 1. },
        nodes: 0,
        iterations: 0,
        order: 0,
        stack: vec![root],
        queue: BinaryHeap::new(),
        solved: BTreeMap::new(),
        best: None,
        floor: INF,
        width: INF,
        unresolved: false,
        heuristic: false,
    }
    .run()
}

impl Search<'_> {
    fn remaining(&self) -> f64 {
        (self.seconds - self.started.elapsed().as_secs_f64()).max(0.)
    }

    fn stopped(&self) -> bool {
        self.remaining() == 0. || self.iterations >= self.iterlim
    }

    /// The requested search gap can include a large objective constant.
    /// The independent proof tolerance cannot.
    fn scale(&self) -> f64 {
        let width = if self.width > 0. { self.width } else { 1. };
        let Some(best) = &self.best else {
            return width.min(1.);
        };
        let offset = self.definition.as_ref().map_or(0., |d| d.offset);
        let value = (self.sign * best.value - offset).abs();
        if !value.is_finite() {
            return 1.;
        }
        value
            .max(1.)
            .min(width)
            .max(self.rounding(best.value) / TOL)
    }

    /// Rounding of an objective value, without its constant.
    fn rounding(&self, best: f64) -> f64 {
        let offset = self.definition.as_ref().map_or(0., |d| d.offset);
        1e-13 * (self.sign * best - offset).abs() + 4. * ulp(best)
    }

    /// The gap that the user allows, and no less than the bounds resolve.
    /// That part shrinks with a tiny objective but does not grow with a
    /// large one, where a better point may lie within any share of it.
    fn allowance(&self, best: f64) -> f64 {
        self.optca
            .max(self.optcr * best.abs())
            .max(RESOLUTION * self.scale().min(1.))
            .max(self.rounding(best))
    }

    fn enough(&self, bound: f64) -> bool {
        self.best.as_ref().is_some_and(|best| {
            bound.is_finite() && bound >= best.value - self.allowance(best.value)
        })
    }

    /// The largest gap of a proven optimum. A generous optcr ends the
    /// search, but proves nothing. A strict one also binds the proof.
    fn proven(&self, best: f64) -> f64 {
        self.allowance(best).min(TOL * self.scale())
    }

    fn is_fixed(&self, bounds: &[Span]) -> bool {
        self.integers.iter().all(|&j| bounds[j].lo == bounds[j].hi)
    }

    fn tighten(&self, bounds: &mut [Span]) -> std::result::Result<(), Empty> {
        if let Some(best) = &self.best {
            let edge = self.sign * (best.value + 1e-3 * self.scale() + 1e-9 * best.value.abs());
            let cutoff = if self.sign > 0. {
                Span { hi: edge, ..ANY }
            } else {
                Span { lo: edge, ..ANY }
            };
            bounds[0].restrict(cutoff, self.p.cols[0].integer)?;
        }
        self.narrow(bounds, TOL, if self.nodes == 1 { 20 } else { 5 })
    }

    /// Keep the points of the box that satisfy each row within the tolerance.
    fn narrow(
        &self,
        bounds: &mut [Span],
        tolerance: f64,
        rounds: usize,
    ) -> std::result::Result<(), Empty> {
        for _ in 0..rounds {
            let mut changed = false;
            for (r, form) in self.p.rows.iter().zip(&self.forms) {
                let Some(form) = form else { continue };
                if self.remaining() == 0. {
                    return Ok(());
                }
                let target = Span {
                    lo: if r.sense == "l" { -INF } else { -tolerance },
                    hi: if r.sense == "g" { INF } else { tolerance },
                };
                changed |= form.require(target, &self.p.cols, bounds)?;
            }
            if !changed {
                break;
            }
        }
        Ok(())
    }

    fn objective(&self, bounds: &[Span]) -> Span {
        let Some(def) = &self.definition else {
            return bounds[0];
        };
        let Some(form) = &self.forms[def.row] else {
            return bounds[0];
        };
        let Some(c) = form.line.a.get(&0) else {
            return bounds[0];
        };
        let mut box_at_zero = bounds.to_vec();
        box_at_zero[0] = ZERO;
        let Ok(value) = form.range(&box_at_zero) else {
            return bounds[0];
        };
        let span = value.neg().over(Span::number(c));
        Span {
            lo: bounds[0].lo.max(span.lo),
            hi: bounds[0].hi.min(span.hi),
        }
    }

    fn bound(&self, bounds: &[Span]) -> f64 {
        let z = self.objective(bounds);
        if self.sign > 0. { z.lo } else { -z.hi }
    }

    /// A bound for the points that satisfy the rows without the tolerance
    /// that the box includes. That tolerance alone can be worth more than
    /// the gap which the user allows.
    fn exact_bound(&self, bounds: &[Span]) -> f64 {
        let mut exact = bounds.to_vec();
        // Perhaps only the tolerance leaves a point. Then this says nothing.
        if self.narrow(&mut exact, 0., 5).is_err() {
            return -INF;
        }
        self.bound(&exact)
    }

    fn rounded(&mut self, bounds: &[Span], x: &[f64]) -> Result<bool> {
        let mut fixed = bounds.to_vec();
        for &j in &self.integers {
            fixed[j] = Span::point(bounds[j].clamp(x[j]).round_ties_even());
        }
        if self.tighten(&mut fixed).is_err() || self.linear_bound(&fixed, x, -INF, 2).is_err() {
            return Ok(false);
        }
        let point = self.fixed(&fixed, x)?;
        Ok(self.accept(point, 0.))
    }

    fn branch(
        &mut self,
        bounds: Vec<Span>,
        point: Vec<f64>,
        other: Option<&[f64]>,
        bound: f64,
        estimate: f64,
    ) -> Result<()> {
        let split = |x: &[f64]| {
            let mut largest = TOL;
            let mut chosen = None;
            for &j in &self.integers {
                let b = bounds[j];
                if b.lo == b.hi {
                    continue;
                }
                let value = b.clamp(x[j]);
                let delta = (value - value.round()).abs();
                if delta > largest {
                    largest = delta;
                    chosen = Some((j, value));
                }
            }
            chosen
        };
        let fractional = split(&point).or_else(|| other.and_then(split));
        let mut pieces;
        let column;
        if let Some((j, value)) = fractional {
            column = j;
            pieces = vec![
                Span {
                    hi: value.floor(),
                    ..bounds[j]
                },
                Span {
                    lo: value.ceil(),
                    ..bounds[j]
                },
            ];
            if value - value.floor() < 0.5 {
                pieces.reverse();
            }
        } else {
            let width = |j: usize| bounds[j].hi - bounds[j].lo;
            let j = self
                .integers
                .iter()
                .copied()
                .filter(|&j| width(j) > 0.)
                .min_by(|&a, &b| width(a).total_cmp(&width(b)))
                .ok_or_else(|| Diagnostic::gap(self.stmt.line, "no MINLP branch column"))?;
            column = j;
            let v = bounds[j].clamp(point[j]).round_ties_even();
            if v.abs() >= 9_007_199_254_740_992. {
                return Err(Diagnostic::gap(
                    self.stmt.line,
                    "MINLP branch beyond consecutive binary64 integers",
                ));
            }
            pieces = vec![
                Span {
                    hi: v - 1.,
                    ..bounds[j]
                },
                Span {
                    lo: v + 1.,
                    ..bounds[j]
                },
                Span::point(v),
            ];
        }
        let start = Rc::<[f64]>::from(point);
        for span in pieces {
            if span.lo > span.hi {
                continue;
            }
            if (self.stack.len() + self.queue.len()).saturating_mul(bounds.len()) > 4_000_000 {
                // Too many open boxes to store. End the search as at its
                // node limit, with the bound of the boxes left out.
                self.nodlim = self.nodes;
                self.floor = self.floor.min(bound);
                self.unresolved = true;
                return Ok(());
            }
            self.order += 1;
            let mut child = Node {
                bound,
                estimate,
                order: self.order,
                bounds: bounds.clone(),
                start: start.clone(),
            };
            child.bounds[column] = span;
            if self.best.is_some() {
                self.queue.push(child);
            } else {
                self.stack.push(child);
            }
        }
        Ok(())
    }

    fn process(&mut self, node: Node) -> Result<()> {
        let mut bounds = node.bounds;
        if self.tighten(&mut bounds).is_err() {
            return Ok(());
        }
        if self.nodes == 1 {
            let span = self.objective(&bounds);
            self.width = (span.hi - span.lo).max(0.);
        }
        let Ok((mut bound, _)) = self.linear_bound(&bounds, &node.start, -INF, 2) else {
            return Ok(());
        };
        if self.enough(bound) {
            self.floor = self.floor.min(bound);
            return Ok(());
        }
        let mut leaf = self.is_fixed(&bounds);
        let trial = if leaf {
            self.fixed(&bounds, &node.start)?
        } else {
            self.relaxation(&bounds, &node.start)?
        };
        let local = trial.local;
        let point = trial.x.clone();
        let mut estimate = match local {
            Local::Minimum => self.sign * point[0],
            Local::Infeasible => INF,
            Local::Unknown => -INF,
        };
        let improved = if leaf {
            self.accept(trial, 0.)
        } else if self.nodes == 1
            || self
                .integers
                .iter()
                .all(|&j| (point[j] - point[j].round()).abs() <= TOL)
        {
            self.rounded(&bounds, &point)?
        } else {
            false
        };
        if improved {
            if self.tighten(&mut bounds).is_err() {
                return Ok(());
            }
            leaf = self.is_fixed(&bounds);
        }
        let target = if leaf { -INF } else { estimate };
        let Ok((found, other)) = self.linear_bound(&bounds, &point, target, 30) else {
            return Ok(());
        };
        bound = bound.max(found);
        if let Some(alternate) = &other
            && (leaf || self.heuristic)
            && !self.enough(bound)
            && !self.stopped()
        {
            // The LP can point to a different basin. An LP point still
            // has to pass the same checks as a local solution.
            if leaf {
                self.accept(Trial::at(alternate.clone()), TOL * self.scale());
            }
            if !self.enough(bound) {
                let retry = self.relaxation(&bounds, alternate)?;
                if retry.local == Local::Minimum {
                    estimate = estimate.min(self.sign * retry.x[0]);
                }
                if leaf {
                    self.accept(retry, 0.);
                }
            }
        }
        if self.nodes == 1
            && self.best.is_none()
            && !self.stopped()
            && let Some(x) = self.integer_start(&bounds, &point)
        {
            self.rounded(&bounds, &x)?;
        }
        bound = bound.max(node.bound);
        if leaf || self.enough(bound) || self.heuristic && self.enough(estimate) {
            self.floor = self.floor.min(bound);
            if leaf && !self.enough(bound) {
                self.heuristic |= self
                    .best
                    .as_ref()
                    .is_none_or(|best| bound < best.value - TOL * self.scale());
                // No point here, also where the solver calls the box infeasible:
                // it only found none near its start.
                self.unresolved |= self.best.is_none();
            }
            return Ok(());
        }
        self.branch(bounds, point, other.as_deref(), bound, estimate)
    }

    fn run(mut self) -> Result<Solution> {
        if !self.stopped()
            && self
                .stack
                .first()
                .is_some_and(|root| self.empty_balance(&root.bounds))
        {
            return Ok(Solution {
                solver: "minlp".into(),
                model_status: if self.integers.is_empty() { 4 } else { 10 },
                solve_status: 1,
                nodes: 1,
                ..Solution::default()
            });
        }
        if !self.stopped()
            && self.improving_ray().is_some()
            && let Some(root) = self.stack.first()
        {
            // Also require a verified starting point with exact integer
            // coordinates. All those coordinates remain fixed on the ray.
            let mut start: Vec<_> = root.bounds.iter().map(|b| b.clamp(0.)).collect();
            for &j in &self.integers {
                start[j] = start[j].round_ties_even();
            }
            if self.accept(Trial::at(start), 0.) {
                return Ok(Solution {
                    solver: "minlp".into(),
                    model_status: 3,
                    solve_status: 1,
                    nodes: 1,
                    ..Solution::default()
                });
            }
        }
        while self.nodes < self.nodlim && !self.stopped() {
            let Some(node) = self.stack.pop().or_else(|| self.queue.pop()) else {
                break;
            };
            if self.enough(node.bound) {
                self.floor = self.floor.min(node.bound);
                continue;
            }
            self.nodes += 1;
            let bound = node.bound;
            if decided(self.process(node))?.is_none() {
                // This box stays open, with the bound of its parent.
                self.floor = self.floor.min(bound);
                self.unresolved = true;
            }
            // Until the first incumbent, descend into the most recently
            // pushed child. Then search all open boxes by best bound.
            if self.best.is_some() && !self.stack.is_empty() {
                self.queue.extend(self.stack.drain(..));
            }
        }
        self.finish()
    }

    fn finish(mut self) -> Result<Solution> {
        let open = !self.stack.is_empty() || !self.queue.is_empty();
        let limit = if self.remaining() == 0. || open && self.nodes >= self.nodlim {
            Some(3)
        } else if self.iterations >= self.iterlim {
            Some(2)
        } else {
            None
        };
        // The search may have run off along an unbounded direction.
        let far = |(v, &a): (&Column, &f64)| a > 1e9 && v.up == INF || a < -1e9 && v.lo == -INF;
        let mut out = Solution {
            solver: "minlp".into(),
            nodes: self.nodes,
            iterations: self.iterations,
            solve_status: 1,
            node_limit: limit == Some(3) && self.remaining() > 0.,
            ..Solution::default()
        };
        if self.best.is_some() {
            let tolerance = TOL * self.scale();
            let proven = self.best.as_ref().map_or(0., |b| self.proven(b.value));
            let best = self
                .best
                .take()
                .ok_or_else(|| Diagnostic::gap(self.stmt.line, "missing MINLP incumbent"))?;
            let lower = self
                .stack
                .iter()
                .chain(&self.queue)
                .fold(self.floor, |v, n| v.min(n.bound));
            let floor = lower.min(best.value);
            let gap = best.value - floor;
            // Do not turn a contradiction between the exact bound and
            // an approximately feasible point into a zero gap.
            let conflict = lower - best.value > tolerance;
            if conflict {
                out.model_status = 7;
                out.solve_status = 4;
            } else if !open && gap.is_finite() && gap <= proven {
                out.model_status = 1;
            } else if let Some(interrupt) = limit {
                out.model_status = 8;
                out.solve_status = interrupt;
            } else if !floor.is_finite()
                && best.point.local != Local::Minimum
                && self.p.cols.iter().zip(&best.point.x).skip(1).any(far)
            {
                out.model_status = 7;
                out.solve_status = 4;
                out.message = NO_BOUND.into();
            } else if !self.integers.is_empty() {
                out.model_status = 8;
            } else if best.point.local == Local::Minimum {
                out.model_status = 2;
            } else {
                out.model_status = 7;
                out.solve_status = 4;
            }
            out.objective = Some(best.point.x[0]);
            out.primal = best.point.x;
            out.duals = best.point.duals;
            out.reduced = best.point.reduced;
            out.levels = best.levels;
            if !conflict {
                out.bound = floor.is_finite().then_some(self.sign * floor);
                out.gap = gap.is_finite().then_some(gap / best.value.abs().max(1.));
            }
        } else if let Some(interrupt) = limit
            && (open || self.unresolved)
        {
            out.model_status = 14;
            out.solve_status = interrupt;
        } else {
            // Only empty boxes show that there is no solution.
            out.model_status = if self.integers.is_empty() { 4 } else { 10 };
            if open || self.unresolved {
                out.model_status = 7;
                out.solve_status = 4;
            }
        }
        // Bounds and empty boxes are proved exactly on the rows as written.
        if matches!(out.model_status, 1 | 2 | 4 | 8 | 10)
            && self.confirmed(&out.primal) != Some(true)
        {
            out.model_status = 7;
            out.solve_status = 4;
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests;
