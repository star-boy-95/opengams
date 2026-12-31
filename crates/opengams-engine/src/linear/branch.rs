//! Best-bound search over integer boxes. Every node uses the verified
//! continuous solver. Snapping a relaxation cannot certify an incumbent
//! unless all its original rows and bounds survive the change.
use super::simplex;
use crate::ast::Solve;
use crate::clock::Instant;
use crate::error::{Diagnostic, Result};
use crate::generate::Problem;
use crate::proof::certificate::{Certificate, strict_gap};
use crate::results::Solution;
use std::cmp::Ordering;
use std::collections::BinaryHeap;

type Bounds = Vec<(f64, f64)>;
struct Node {
    bound: f64,
    id: usize,
    bounds: Bounds,
}
impl Ord for Node {
    fn cmp(&self, other: &Self) -> Ordering {
        // Smallest signed objective first. Equal priorities preserve
        // insertion order, including for the two sides of a branch.
        other
            .bound
            .total_cmp(&self.bound)
            .then_with(|| other.id.cmp(&self.id))
    }
}
impl PartialOrd for Node {
    fn partial_cmp(&self, o: &Self) -> Option<Ordering> {
        Some(self.cmp(o))
    }
}
impl PartialEq for Node {
    fn eq(&self, o: &Self) -> bool {
        self.cmp(o).is_eq()
    }
}
impl Eq for Node {}

struct Search<'a> {
    problem: &'a Problem,
    solve: &'a Solve,
    start: Instant,
    seconds: f64,
    nodlim: i64,
    absolute: f64,
    relative: f64,
    strict: bool,
    sign: f64,
    integers: Vec<usize>,
    open: BinaryHeap<Node>,
    next_id: usize,
    nodes: i64,
    iterations: i32,
    interrupted: Option<u8>,
    /// A node was dropped that is feasible within the tolerances only.
    near: bool,
    unresolved: f64,
    best: f64,
    incumbent: Option<Solution>,
}

impl<'a> Search<'a> {
    fn new(p: &'a Problem, s: &'a Solve) -> Self {
        let option = |name: &str, fallback: f64| p.options.get(name).copied().unwrap_or(fallback);
        let absolute = option("optca", 1e-9);
        let relative = option("optcr", 1e-6);
        Self {
            problem: p,
            solve: s,
            start: Instant::now(),
            seconds: option("reslim", 60.),
            nodlim: option("nodlim", 10000.) as i64,
            absolute,
            relative,
            strict: strict_gap(p),
            sign: if s.maximize { -1. } else { 1. },
            integers: p
                .cols
                .iter()
                .enumerate()
                .filter_map(|(j, v)| v.integer.then_some(j))
                .collect(),
            open: BinaryHeap::new(),
            next_id: 1,
            nodes: 0,
            iterations: 0,
            interrupted: None,
            near: false,
            unresolved: f64::INFINITY,
            best: f64::INFINITY,
            incumbent: None,
        }
    }

    fn remaining(&self) -> f64 {
        (self.seconds - self.start.elapsed().as_secs_f64()).max(0.)
    }
    fn out_of_nodes(&self) -> bool {
        self.nodes >= self.nodlim && self.remaining() > 0.
    }
    fn proof_tol(&self, value: f64) -> f64 {
        1e-9f64.min(self.absolute.max(self.relative * value.abs()))
    }
    fn stop(&self, ms: u8, ss: u8) -> Solution {
        Solution {
            solver: "bnb".into(),
            model_status: ms,
            solve_status: ss,
            nodes: self.nodes,
            node_limit: ss == 3 && self.out_of_nodes(),
            iterations: self.iterations,
            ..Default::default()
        }
    }
    fn interrupt(&mut self, code: u8, bound: f64) {
        if code == 3 || self.interrupted.is_none() {
            self.interrupted = Some(code);
        }
        self.unresolved = self.unresolved.min(bound);
    }

    fn root(&mut self) -> Option<Bounds> {
        let mut bounds = vec![];
        for v in &self.problem.cols {
            if v.integer {
                let (mut lo, mut up) = ((v.lo - 1e-9).ceil(), (v.up + 1e-9).floor());
                if self.strict && (lo < v.lo || up > v.up) {
                    self.interrupted = Some(4);
                    lo = v.lo.ceil();
                    up = v.up.floor();
                }
                if lo > up {
                    return None;
                }
                // Integer rounding produces an ordinary zero. Negative
                // floating zero would be exported as the GAMS value EPS.
                bounds.push((lo + 0., up + 0.));
            } else if v.lo > v.up + 1e-7 {
                return None;
            }
        }
        Some(bounds)
    }

    fn relax(&mut self, bounds: &Bounds) -> Result<Solution> {
        let mut lp = self.problem.clone();
        for (&j, &(lo, up)) in self.integers.iter().zip(bounds) {
            let v = &mut lp.cols[j];
            v.integer = false;
            v.lo = lo;
            v.up = up;
        }
        lp.options.insert("reslim".into(), self.remaining());
        let candidate = simplex::verified(&lp, self.solve)?;
        self.iterations = self.iterations.saturating_add(candidate.iterations);
        Ok(candidate)
    }

    /// The relaxation can hold within the tolerances of the simplex
    /// method although no point satisfies the rows as written. Such a
    /// node contains no integer solution. Other solutions may be used,
    /// but without any the model is not called infeasible for it.
    fn excluded(&self, bounds: &Bounds) -> bool {
        use crate::proof::exact_lp::{self, Verdict};
        let mut lp = self.problem.clone();
        for (&j, &(lo, up)) in self.integers.iter().zip(bounds) {
            lp.cols[j].lo = lo;
            lp.cols[j].up = up;
        }
        Certificate::new(&lp, self.solve.maximize, 0.).is_some_and(|c| c.infeasible())
            || exact_lp::solve(&lp, self.solve.maximize, self.remaining())
                .is_some_and(|r| matches!(r.verdict, Verdict::Infeasible))
    }

    fn fractional(&self, x: &[f64], bounds: &Bounds, tol: f64) -> Option<(usize, f64)> {
        let mut best = None;
        let mut score = -1.;
        for (i, (&j, &(lo, up))) in self.integers.iter().zip(bounds).enumerate() {
            let v = x[j];
            let fraction = (v - v.round_ties_even()).abs();
            if fraction <= tol {
                continue;
            }
            let left = v.floor() >= lo - 1e-12 && v.floor() < up - 1e-12;
            let right = v.ceil() <= up + 1e-12 && v.ceil() > lo + 1e-12;
            let rank = if tol >= 1e-6 {
                0.5 - (fraction - 0.5).abs()
            } else {
                fraction
            };
            if (left || right) && rank > score {
                score = rank;
                best = Some((i, v));
            }
        }
        best
    }
    fn split(&mut self, bounds: &Bounds, i: usize, x: f64, priority: f64) {
        // Too many open nodes to store count as a limit of the solve.
        if self.open.len().saturating_mul(bounds.len()) >= 8_000_000 {
            return self.interrupt(3, priority);
        }
        let (lo, up) = bounds[i];
        let mut child = |l: f64, u: f64| {
            if l > u || (l, u) == (lo, up) {
                return;
            }
            let mut range = bounds.clone();
            range[i] = (l, u);
            self.open.push(Node {
                bound: priority + 0.,
                id: self.next_id,
                bounds: range,
            });
            self.next_id += 1;
        };
        if x.fract() == 0. {
            child(lo, x - 1.);
            child(x, x);
            child(x + 1., up);
        } else {
            child(lo, up.min(x.floor()));
            child(lo.max(x.ceil()), up);
        }
    }
    fn keep(&mut self, out: Solution) {
        if let Some(z) = out.objective {
            let value = self.sign * z;
            if value < self.best - self.proof_tol(self.best).min(1e-12) {
                self.best = value;
                self.incumbent = Some(out);
            }
        }
    }

    fn visit(&mut self, bounds: &Bounds, mut lp: Solution, value: f64) -> Result<()> {
        if let Some((i, x)) = self.fractional(&lp.primal, bounds, 1e-6) {
            self.split(bounds, i, x, value);
            return Ok(());
        }
        let mut fixed = bounds.clone();
        let mut point = lp.primal.clone();
        let mut largest = 0f64;
        for (&j, b) in self.integers.iter().zip(&mut fixed) {
            let a = point[j];
            let k = a.round_ties_even().max(b.0).min(b.1) + 0.;
            largest = largest.max((a - a.round_ties_even()).abs());
            point[j] = k;
            *b = (k, k);
        }
        if largest <= 1e-12
            && !self.strict
            && simplex::feasible(self.problem, &point, 1e-6, true) == Some(true)
        {
            lp.primal = point;
            self.keep(lp);
            return Ok(());
        }
        // A rounded integer can break a constraint by many units. Solve
        // again with those integer columns fixed before accepting it.
        let mut candidate = self.relax(&fixed)?;
        let mut verified = false;
        if matches!(candidate.solve_status, 2 | 3) {
            self.interrupt(candidate.solve_status, value);
        } else if candidate.model_status == 1
            && let Some(z) = candidate.objective
        {
            for &j in &self.integers {
                candidate.primal[j] = candidate.primal[j].round_ties_even();
            }
            if simplex::feasible(self.problem, &candidate.primal, 1e-6, true) == Some(true) {
                self.keep(candidate);
                verified = true;
                if self.sign * z <= value + self.proof_tol(self.sign * z) {
                    return Ok(());
                }
            }
        }
        let branch = self.fractional(&lp.primal, bounds, 1e-14).or_else(|| {
            if !self.strict {
                return None;
            }
            let i = bounds.iter().position(|(lo, up)| lo < up)?;
            Some((i, lp.primal[self.integers[i]].round_ties_even()))
        });
        if let Some((i, x)) = branch {
            self.split(bounds, i, x, value);
        } else if !verified {
            self.interrupt(4, value);
        }
        Ok(())
    }

    fn prune(&mut self, priority: f64) -> bool {
        if self.incumbent.is_none() {
            return false;
        }
        if priority >= self.best - self.proof_tol(self.best) {
            return true;
        }
        let gap = self.best - priority;
        if self.absolute > 0. && gap <= self.absolute
            || self.relative > 0. && gap / self.best.abs().max(1.) <= self.relative
        {
            self.unresolved = self.unresolved.min(priority);
            return true;
        }
        false
    }

    fn run(&mut self, feasibility: bool) -> Result<Solution> {
        if self.integers.is_empty() {
            let mut out = simplex::verified(self.problem, self.solve)?;
            out.solver = "bnb".into();
            return Ok(out);
        }
        let Some(bounds) = self.root() else {
            return Ok(if self.interrupted.is_some() {
                self.stop(7, 4)
            } else {
                self.stop(10, 1)
            });
        };
        let root = self.relax(&bounds)?;
        self.nodes = 1;
        if matches!(root.solve_status, 2 | 3) {
            return Ok(self.stop(14, root.solve_status));
        }
        if root.model_status == 4 {
            return Ok(self.stop(10, 1));
        }
        if root.model_status == 3 {
            if feasibility {
                return Err(Diagnostic::gap(
                    self.solve.line,
                    "unbounded constant feasibility objective",
                ));
            }
            return self.unbounded();
        }
        if root.model_status != 1 || root.objective.is_none() {
            let ms = if root.model_status == 7 && root.solve_status == 4 {
                7
            } else {
                14
            };
            return Ok(self.stop(ms, root.solve_status));
        }
        let priority = self.sign * root.objective.unwrap_or_default();
        self.visit(&bounds, root, priority)?;
        let mut limit = false;
        while !self.open.is_empty() {
            if self.nodes >= self.nodlim || self.remaining() == 0. {
                limit = true;
                break;
            }
            let Some(node) = self.open.pop() else {
                break;
            };
            if self.prune(node.bound) {
                self.open.clear();
                break;
            }
            let result = self.relax(&node.bounds)?;
            self.nodes += 1;
            if result.model_status == 4 {
                continue;
            }
            let Some(z) = result.objective.filter(|_| result.model_status == 1) else {
                // A gap of zero keeps such a node open, as in the reference,
                // unless the search has to replace an invalid point.
                let settle = !self.strict || self.problem.options.contains_key("_settle_nodes");
                if settle && result.solve_status == 4 && self.excluded(&node.bounds) {
                    self.near = true;
                } else {
                    self.interrupt(result.solve_status, node.bound);
                }
                continue;
            };
            let bound = self.sign * z;
            if !self.prune(bound) {
                self.visit(&node.bounds, result, bound)?;
            }
        }
        let Some(mut out) = self.incumbent.take() else {
            return Ok(if limit {
                self.stop(14, 3)
            } else if let Some(status) = self.interrupted.or(self.near.then_some(4)) {
                self.stop(14, status)
            } else {
                self.stop(10, 1)
            });
        };
        let bound = self
            .best
            .min(self.unresolved)
            .min(self.open.peek().map_or(f64::INFINITY, |n| n.bound));
        let distance = (self.best - bound).max(0.);
        let proven = !limit && self.interrupted.is_none() && distance <= self.proof_tol(self.best);
        out.solver = "bnb".into();
        out.model_status = if proven { 1 } else { 8 };
        out.solve_status = if limit {
            3
        } else {
            self.interrupted.unwrap_or(1)
        };
        out.bound = Some(self.sign * bound);
        out.gap = Some(if proven {
            0.
        } else {
            distance / self.best.abs().max(1.)
        });
        out.iterations = self.iterations;
        out.nodes = self.nodes;
        out.node_limit = limit && self.out_of_nodes();
        Ok(out)
    }
    fn unbounded(&mut self) -> Result<Solution> {
        use crate::algebra::Step;
        use crate::generate::Column;
        // A rational improving ray of the relaxation can be multiplied
        // by a common denominator to take integral steps. It still needs
        // an integer-feasible point. Minimize a new, fixed zero column.
        let mut p = self.problem.clone();
        let place = (0..p.cols.len()).map(|j| Some(j + 1)).collect::<Vec<_>>();
        p.cols.insert(
            0,
            Column {
                name: String::new(),
                key: vec![],
                lo: 0.,
                up: 0.,
                initial: 0.,
                integer: false,
            },
        );
        for r in &mut p.rows {
            if let Some(ref mut a) = r.affine {
                a.remap(&place);
            }
            for item in r.expression.iter_mut().chain(&mut r.folded) {
                if let Step::Column(j) = item {
                    *j += 1;
                }
            }
        }
        p.options.insert("optcr".into(), 0.);
        p.options.insert("optca".into(), 0.);
        p.options
            .insert("nodlim".into(), self.nodlim.min(5000) as f64);
        p.options.insert("reslim".into(), self.remaining());
        let solve = Solve {
            line: self.solve.line,
            name: self.solve.name.clone(),
            kind: "mip".into(),
            objective: String::new(),
            maximize: false,
        };
        let res = Search::new(&p, &solve).run(true)?;
        self.iterations = self.iterations.saturating_add(res.iterations);
        self.nodes += res.nodes;
        Ok(match res.model_status {
            10 => self.stop(10, 1),
            1 | 8 => {
                if res.primal.get(1..).is_some_and(|x| {
                    Certificate::new(self.problem, self.solve.maximize, 0.)
                        .is_some_and(|c| c.has_ray_base(self.problem, x))
                }) {
                    self.stop(3, 1)
                } else {
                    self.stop(7, 4)
                }
            }
            _ => Solution {
                node_limit: res.node_limit,
                ..self.stop(14, 3)
            },
        })
    }
}

pub(super) fn solve(p: &Problem, s: &Solve) -> Result<Solution> {
    let mut result = Search::new(p, s).run(false)?;
    if matches!(result.model_status, 1 | 3 | 8 | 10) && crate::proof::changed(p, &result.primal)? {
        super::unproven(&mut result);
    }
    if matches!(result.model_status, 1 | 8) {
        crate::proof::verify_export(p, &result, s.maximize, s.line)?;
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn rounded_binary_lower_bound_is_not_eps() {
        let source = "binary variable b; variable z; equation e; e.. z=e=b; model m/all/; option mip=bnb; solve m using mip min z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["primal"], json!([0., 0.]), "{out}");
    }

    #[test]
    fn best_bound_and_node_limit() {
        for (limit, ms, ss, nodes) in [
            ("", 1, 1, 3.),
            ("option nodlim=1; m.nodlim=0;", 1, 1, 3.),
            ("m.nodlim=1;", 14, 3, 1.),
        ] {
            let source = format!(
                "integer variable x; variable z; x.lo=0;x.up=4;equations a,b; a..2*x=l=5;b..z=e=x; model m/all/; option mip=bnb; {limit}solve m using mip max z;"
            );
            let out = run(&Job {
                source,
                ..Default::default()
            });
            let r = &out["solves"][0];
            assert_eq!(r["model_status"], ms, "{out}");
            assert_eq!(r["solve_status"], ss);
            assert_eq!(out["state"]["models"]["m"]["results"]["nodusd"], nodes);
            if ms == 1 {
                assert_eq!(r["primal"], json!([2., 2.]));
                assert_eq!(r["duals"], json!([0., 1.]));
                assert_eq!(r["best_bound"], 2.);
            } else {
                assert_eq!(r["primal"], json!([]));
            }
        }
    }
    #[test]
    fn improving_ray_requires_an_integer_feasible_base() {
        for (n, ms) in [(1, 10), (2, 3)] {
            let source = format!(
                "integer variable x; variables z,y;equations a,b;a..2*x=e={n};b..z=e=y+x;model m/all/;option mip=bnb;solve m using mip max z;"
            );
            let out = run(&Job {
                source,
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], ms, "{out}");
        }
    }
}
