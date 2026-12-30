//! Prove a claim about an integer model, or about rows with irrational
//! coefficients. HiGHS solves the linear relaxations of a plain search, and
//! only the bounds and contradictions that follow from its prices for every
//! coefficient within its rounding count.
use super::{Interface, clean, restore_primal, scaled};
use crate::algebra::Affine;
use crate::ast::Solve;
use crate::generate::{Column, Problem};
use crate::proof::certificate::{
    Certificate, Program, WrittenRow, irrational, limits, written_rows,
};
use crate::rational::Q;
use crate::results::Solution;
use crate::scaling::Scales;
use num_traits::ToPrimitive;
use opengams_native::Session;
use std::time::Instant;

/// What the signed objective of every point has to satisfy.
pub(super) enum Goal {
    Reach(Q),
    Exceed(Q),
    /// There is no point at all.
    Empty,
}

impl Goal {
    fn met(&self, bound: &Q) -> bool {
        match self {
            Self::Reach(goal) => bound >= goal,
            Self::Exceed(goal) => bound > goal,
            Self::Empty => false,
        }
    }

    /// Whether exact prices could still reach the goal.
    fn close(&self, bound: f64) -> bool {
        match self {
            Self::Reach(goal) | Self::Exceed(goal) => goal
                .to_f64()
                .is_some_and(|goal| bound >= goal - 1e-9 * goal.abs().max(1.)),
            Self::Empty => false,
        }
    }
}

pub(super) struct Limit {
    pub nodes: usize,
    /// Simplex iterations times the nonzeros of the model. Unlike a time,
    /// it gives the same answer on every computer.
    pub work: f64,
    pub until: Option<Instant>,
}

#[derive(PartialEq, Eq)]
pub(super) enum Outcome {
    Proven,
    /// The limits were reached first.
    Open,
    /// The goal is wrong, or the prices of a relaxation prove nothing.
    Failed,
}

/// Search the whole model for a point that misses the goal.
pub(super) fn search(p: &Problem, s: &Solve, goal: &Goal, limit: &Limit) -> Outcome {
    Search::new(p, s).map_or(Outcome::Failed, |mut search| search.run(p, goal, limit))
}

/// A linear relaxation with its coefficients enclosed.
struct Relaxation {
    p: Problem,
    s: Solve,
    program: Program,
    scales: Scales,
    session: Session,
}

/// Bounds of all columns at one node of the search.
type Bounds = Vec<(f64, f64)>;

impl Relaxation {
    fn new(p: Problem, s: Solve, rows: Vec<WrittenRow>) -> Option<Self> {
        let bounds: Bounds = p.cols.iter().map(|v| (v.lo, v.up)).collect();
        let scales = Interface::Highs.scales(&p, &bounds, false)?;
        let rows_in_order = Interface::Highs.rows(&p, false);
        let lp = scaled(&p, &s, Interface::Highs, &bounds, &scales, &rows_in_order).ok()?;
        // Presolve would discard the last basis.
        let mut limits_of_solver = Interface::Highs.limits(&p, false);
        limits_of_solver.disable_presolve = true;
        limits_of_solver.iterations = None;
        Some(Self {
            program: Program::new(rows, limits(&p.cols)?, s.maximize)?,
            session: Session::new(&lp, &limits_of_solver).ok()?,
            p,
            s,
            scales,
        })
    }

    /// A candidate in the units of the model. Its status and its numbers
    /// have not been verified.
    fn solve(&mut self, bounds: &[(f64, f64)]) -> Option<Solution> {
        for (v, &(lo, up)) in self.p.cols.iter_mut().zip(bounds) {
            v.lo = lo;
            v.up = up;
        }
        let scaled = |end: fn(&Column) -> f64| -> Vec<f64> {
            let cols = self.p.cols.iter().zip(&self.scales.cols);
            cols.map(|(v, k)| end(v) * k).collect()
        };
        let (lower, upper) = (scaled(|v| v.lo), scaled(|v| v.up));
        let found = self.session.solve(&lower, &upper).ok()?;
        let mut out = Solution {
            model_status: Interface::Highs.status(found.status, false, true, None).0,
            iterations: found.iterations,
            ..Solution::default()
        };
        if out.model_status == 1 {
            let sign = Interface::Highs.objective_sign(self.s.maximize);
            out.primal = restore_primal(&found.primal, &self.scales);
            out.objective = Some(*out.primal.first()?);
            let duals = found.duals.iter().zip(&self.scales.rows);
            out.duals = duals.map(|(d, k)| clean(sign * d, 1e-11) / k).collect();
            self.program.limit(limits(&self.p.cols)?);
        }
        Some(out)
    }
}

struct Search {
    lp: Relaxation,
    violations: Option<Relaxation>,
    exact: bool,
}

impl Search {
    fn new(p: &Problem, s: &Solve) -> Option<Self> {
        let mut lp = p.clone();
        for v in &mut lp.cols {
            v.integer = false;
        }
        Some(Self {
            lp: Relaxation::new(
                lp,
                Solve {
                    kind: "lp".into(),
                    ..s.clone()
                },
                written_rows(p)?,
            )?,
            violations: None,
            exact: !irrational(p),
        })
    }

    fn run(&mut self, p: &Problem, goal: &Goal, limit: &Limit) -> Outcome {
        let size = p.nonzeros() as f64;
        let mut work = 0.;
        let mut open: Vec<Bounds> = vec![p.cols.iter().map(|v| (v.lo, v.up)).collect()];
        for _ in 0..limit.nodes {
            let Some(bounds) = open.pop() else {
                return Outcome::Proven;
            };
            if work > limit.work || limit.until.is_some_and(|t| Instant::now() >= t) {
                return Outcome::Open;
            }
            let Some(out) = self.lp.solve(&bounds) else {
                return Outcome::Failed;
            };
            work += size * f64::from(out.iterations.max(10));
            match out.model_status {
                1 => (),
                4 if self.contradicts(&bounds).is_some() => continue,
                _ => return Outcome::Failed,
            }
            if self.reaches(goal, &out).is_some() {
                continue;
            }
            let distance = |x: f64| (x - x.round()).abs();
            let Some((j, x)) = p
                .cols
                .iter()
                .zip(&out.primal)
                .enumerate()
                .filter(|(_, (v, x))| v.integer && distance(**x) > 1e-6)
                .map(|(j, (_, &x))| (j, x))
                .max_by(|(_, a), (_, b)| distance(*a).total_cmp(&distance(*b)))
            else {
                return Outcome::Failed;
            };
            let mut above = bounds.clone();
            above[j].0 = x.ceil();
            let mut below = bounds;
            below[j].1 = x.floor();
            open.extend([above, below]);
        }
        if open.is_empty() {
            Outcome::Proven
        } else {
            Outcome::Open
        }
    }

    fn reaches(&self, goal: &Goal, out: &Solution) -> Option<()> {
        let bound = self.lp.program.lower_bound(&out.duals);
        if bound.and_then(Q::from_float).is_some_and(|b| goal.met(&b)) {
            return Some(());
        }
        // A gap of zero needs the exact prices.
        let z = if self.lp.s.maximize {
            -out.objective?
        } else {
            out.objective?
        };
        if !self.exact || !goal.close(z) {
            return None;
        }
        let cert = Certificate::new(&self.lp.p, self.lp.s.maximize, out.objective?)?;
        goal.met(&cert.bound(out)?).then_some(())
    }

    fn contradicts(&mut self, bounds: &[(f64, f64)]) -> Option<()> {
        if self.violations.is_none() {
            self.violations = Some(violations(&self.lp.p, &self.lp.s)?);
        }
        let trial = self.violations.as_mut()?;
        let mut all: Bounds = trial.p.cols.iter().map(|v| (v.lo, v.up)).collect();
        all[1..=bounds.len()].copy_from_slice(bounds);
        trial.positive(&all)
    }
}

/// Every point violates some row: the least sum of all violations is
/// certainly positive.
pub(super) fn infeasible(p: &Problem, s: &Solve) -> Option<()> {
    let mut trial = violations(p, s)?;
    let bounds: Bounds = trial.p.cols.iter().map(|v| (v.lo, v.up)).collect();
    trial.positive(&bounds)
}

impl Relaxation {
    fn positive(&mut self, bounds: &[(f64, f64)]) -> Option<()> {
        let out = self.solve(bounds)?;
        (out.model_status == 1 && self.program.lower_bound(&out.duals)? > 0.).then_some(())
    }
}

/// Minimize the sum of all violations.
fn violations(p: &Problem, s: &Solve) -> Option<Relaxation> {
    let n = p.cols.len();
    let column = |lo: f64| Column {
        name: String::new(),
        key: Vec::new(),
        lo,
        up: f64::INFINITY,
        initial: 0.,
        integer: false,
    };
    let mut trial = p.clone();
    trial.cols.insert(0, column(f64::NEG_INFINITY));
    for v in &mut trial.cols {
        v.integer = false;
    }
    let place: Vec<_> = (1..=n).map(Some).collect();
    let mut written = Vec::with_capacity(p.rows.len() + 1);
    for (row, exact) in trial.rows.iter_mut().zip(written_rows(p)?) {
        let mut slacks = Vec::new();
        let mut affine = row.affine.take()?;
        affine.remap(&place);
        let scale = affine.terms.values().fold(0f64, |m, a| m.max(a.abs()));
        for (sense, sign) in [("g", 1.), ("l", -1.)] {
            if row.sense == "e" || row.sense == sense {
                let j = trial.cols.len();
                trial.cols.push(column(0.));
                // A free row still counts for the numbering of prices.
                let unit = sign * if scale > 0. { scale } else { 1. };
                affine = affine.add(Affine::column(j).scaled(unit), false);
                slacks.push((j, unit));
            }
        }
        written.push(exact.elastic(&slacks));
        *row = row.replaced(row.sense, affine);
    }
    let mut total = Affine::column(0);
    for j in n + 1..trial.cols.len() {
        total = total.add(Affine::column(j), true);
    }
    let sum = trial.rows.first()?.replaced("e", total);
    trial.rows.push(sum);
    written.push(WrittenRow::total(n + 1..trial.cols.len()));
    let search = Solve {
        kind: "lp".into(),
        maximize: false,
        ..s.clone()
    };
    Relaxation::new(trial, search, written)
}

#[cfg(all(test, feature = "native"))]
mod tests {
    use crate::{Job, run};

    fn statuses(source: &str) -> Vec<u64> {
        let v = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let solves = v["solves"].as_array().expect("solves");
        solves
            .iter()
            .filter_map(|s| s["model_status"].as_u64())
            .collect()
    }

    #[test]
    fn a_default_gap_needs_more_than_the_word_of_the_solver() {
        // The optimum is -1e-6 at (1, 2, 0). HiGHS calls -1.9e10 optimal.
        for (solver, gap) in [("highs", 0.1), ("highs", 1e-6), ("bnb", 0.1)] {
            let source = format!(
                "integer variables x0, x1, x2; x0.up = 1; x1.up = 2; x2.up = 3; variable z;
                 equations o, e0, e1; option mip = {solver};
                 o.. z =e= -1.6e-5*x0 - 1.7e10*x1 - 1.9e10*x2 + 34000000000.000015;
                 e0.. 3e6*x0 + 7e6*x1 + 5e6*x2 =g= 1.6e7;
                 e1.. 7e-9*x0 + 1e-9*x1 + 7e-9*x2 =g= 7e-9;
                 model m /all/; m.optcr = {gap}; solve m using mip max z;"
            );
            assert_eq!(statuses(&source), [8], "{solver} {gap}");
        }
    }

    #[test]
    fn ordinary_irrational_coefficients_keep_their_verdicts() {
        let model = |columns: &str, sense: &str, kind: &str| {
            format!(
                "Set i /i1*i30/; Alias(i,j); {columns} Variables x(i); Variable z; Equations obj, eq(i);
                 obj.. z =e= sum(i, exp(-0.05*ord(i))*x(i));
                 eq(i).. 60*x(i) + sum(j, 0.1*sqrt(ord(i) + ord(j))*x(j)) {sense} ord(i);
                 Model m /all/; Solve m using {kind} z;"
            )
        };
        for (columns, sense, kind, expected) in [
            ("Free", "=e=", "lp min", 1),
            ("Free", "=g=", "lp min", 1),
            ("Free", "=g=", "lp max", 3),
            ("Positive", "=l=", "lp max", 1),
            ("Integer", "=l=", "mip max", 1),
            ("Integer", "=g=", "mip max", 3),
        ] {
            let source = model(columns, sense, kind);
            let found = statuses(&source);
            assert_eq!(found, [expected], "{columns} {sense} {kind}");
        }
        assert_eq!(
            statuses(
                "Set i /1*4/; Positive Variable x(i); Variable z; x.up(i) = 1; Equations obj, need;
                 obj.. z =e= sum(i, x(i)); need.. sum(i, sqrt(ord(i))*x(i)) =g= 7;
                 Model m /all/; Solve m using lp min z;"
            ),
            [4]
        );
    }

    #[test]
    fn a_coefficient_that_cancels_still_withholds_the_verdict() {
        for source in [
            "Positive Variables x, y; Variable z; x.up = 1; Equations o, ey, e; o.. z =e= x; ey.. y =e= 0;
             e.. 1e8*(sin(1) - 0.8414709848078965)*x + y =l= 0;
             Model m /all/; Solve m using lp max z; x.lo = 0.8; Solve m using lp max z;",
            "Variables x, y, z; Equations a, b; a.. y =e= sqrt(2)*x; b.. z =e= y - 1.4142135623730951*x;
             Model m /all/; Solve m using lp max z;",
        ] {
            assert!(statuses(source).iter().all(|&s| s == 7), "{source}");
        }
    }
}
