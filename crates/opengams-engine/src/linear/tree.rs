//! Prove a claim about an integer model, or about rows with irrational
//! coefficients. HiGHS solves the linear relaxations of a plain search, and
//! only the bounds and contradictions that follow from its prices for every
//! coefficient within its rounding count.
use super::{Interface, clean, restore_primal, scaled};
use crate::algebra::{Affine, Step};
use crate::arithmetic::Op;
use crate::ast::Solve;
use crate::clock::Instant;
use crate::generate::{Column, Problem};
use crate::proof::certificate::{
    Certificate, Program, WrittenRow, irrational, limits, written_rows,
};
use crate::rational::Q;
use crate::results::Solution;
use crate::scaling::Scales;
use num_traits::{ToPrimitive, Zero};
use opengams_native::Session;
use std::time::Duration;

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

/// The longest search for exact prices that prove a node infeasible.
const EXACT: Duration = Duration::from_secs(5);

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
            out.primal = restore_primal(&found.primal, &self.scales, 1.);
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
                4 if self.contradicts(&bounds, limit.until).is_some() => continue,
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

    fn contradicts(&mut self, bounds: &[(f64, f64)], until: Option<Instant>) -> Option<()> {
        if self.violations.is_none() {
            self.violations = Some(violations(&self.lp.p, &self.lp.s, 0.)?);
        }
        let trial = self.violations.as_mut()?;
        let mut all: Bounds = trial.p.cols.iter().map(|v| (v.lo, v.up)).collect();
        all[1..=bounds.len()].copy_from_slice(bounds);
        if trial.positive(&all, self.exact, until).is_some() {
            return Some(());
        }
        // Rounded prices prove nothing beside a column without a bound.
        let lp = &self.lp;
        let proven = || Certificate::new(&lp.p, lp.s.maximize, 0.).is_some_and(|c| c.infeasible());
        (self.exact && proven()).then_some(())
    }
}

/// Every point violates some row: the least sum of all violations is
/// certainly positive. After the time the question stays open.
pub(super) fn infeasible(p: &Problem, s: &Solve, until: Option<Instant>) -> Option<()> {
    let mut trial = violations(p, s, 0.)?;
    let bounds: Bounds = trial.p.cols.iter().map(|v| (v.lo, v.up)).collect();
    if !irrational(p) {
        return trial.positive(&bounds, true, until);
    }
    if trial.positive(&bounds, false, until).is_some() {
        return Some(());
    }
    // With enclosed coefficients no price can cancel exactly on a column
    // without a bound, and there can be too many of them to correct. Prices
    // that leave a margin on each such column need no correction.
    let least = trial.solve(&bounds).filter(|out| out.model_status == 1)?;
    let largest = least.primal.iter().fold(1f64, |m, x| m.max(x.abs()));
    // A column that can grow for ever must not make the search unbounded.
    let mut capped = bounds.clone();
    for (lo, up) in &mut capped[1..=p.cols.len()] {
        match (lo.is_finite(), up.is_finite()) {
            (true, false) => *up = *lo + FAR * largest,
            (false, true) => *lo = *up - FAR * largest,
            _ => (),
        }
    }
    MARGINS.into_iter().find_map(|margin| {
        if until.is_some_and(|t| Instant::now() >= t) {
            return None;
        }
        let mut firm = violations(p, s, margin)?;
        let out = firm.solve(&capped).filter(|out| out.model_status == 1)?;
        // Only the prices count. The bound holds without margin and caps.
        let bound = trial.program.lower_bound(&out.duals)?;
        (bound > 0.).then_some(())
    })
}

/// Margins relative to the largest term of a column, all above the tolerance
/// of the solver.
const MARGINS: [f64; 2] = [1e-5, 1e-3];
/// How far a column can go in that search, relative to the largest level.
const FAR: f64 = 1e3;

impl Relaxation {
    fn positive(
        &mut self,
        bounds: &[(f64, f64)],
        exact: bool,
        until: Option<Instant>,
    ) -> Option<()> {
        let out = self.solve(bounds).filter(|out| out.model_status == 1)?;
        let bound = self.program.lower_bound(&out.duals);
        if bound.is_some_and(|b| b > 0.) {
            return Some(());
        }
        // Rounded prices leave a rest on a column without a bound. In a
        // cycle such as u1 < u2 < u1 only exact ones cancel.
        let least = out.objective.filter(|z| exact && *z > 0.)?;
        let cert = Certificate::new(&self.p, false, least)?;
        // Exact fractions can grow long in a general matrix.
        let most = Instant::now() + EXACT;
        let until = Some(until.map_or(most, |t| t.min(most)));
        (cert.bound_until(&out, until)? > Q::zero()).then_some(())
    }
}

/// Minimize the sum of all violations. With a margin, every column without a
/// bound on one side earns something on the way there. Its price must then
/// stay clear of zero.
fn violations(p: &Problem, s: &Solve, margin: f64) -> Option<Relaxation> {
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
    let mut sizes = vec![0f64; n + 1];
    let mut written = Vec::with_capacity(p.rows.len() + 1);
    for (row, exact) in trial.rows.iter_mut().zip(written_rows(p)?) {
        let mut slacks = Vec::new();
        let mut affine = row.affine.take()?;
        affine.remap(&place);
        let scale = affine.terms.values().fold(0f64, |m, a| m.max(a.abs()));
        if row.sense != "n" && scale > 0. {
            for (&j, a) in &affine.terms {
                let size = &mut sizes[j];
                *size = size.max(a.abs() / scale);
            }
        }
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
        // The exact proof has to read the row as written. Its collected
        // coefficients are rounded.
        let mut steps = std::mem::take(&mut row.expression);
        for step in &mut steps {
            if let Step::Column(j) = step {
                *j += 1;
            }
        }
        for &(j, unit) in &slacks {
            steps.extend([
                Step::Number(unit),
                Step::Column(j),
                Step::Binary(Op::Mul),
                Step::Binary(Op::Add),
            ]);
        }
        *row = row.replaced(row.sense, affine);
        row.expression = steps;
    }
    let mut total = Affine::column(0);
    for j in n + 1..trial.cols.len() {
        total = total.add(Affine::column(j), true);
    }
    if margin > 0. {
        for (j, v) in trial.cols.iter().enumerate().take(n + 1).skip(1) {
            let earns = match (v.lo.is_finite(), v.up.is_finite()) {
                (true, false) => margin * sizes[j],
                (false, true) => -margin * sizes[j],
                _ => continue,
            };
            total = total.add(Affine::column(j).scaled(earns), false);
        }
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
    fn two_solvers_that_lose_the_same_digits_prove_nothing() {
        // The optimum is 1.7e-8 at x1 = 2. Both solvers stay at -1.4e7.
        let source = "integer variables x0,x1,x2,x3; variable z; equations o,e;
            x0.up=3; x1.up=2; x2.up=1; x3.up=3;
            o.. z =e= 14*x0 + 7e6*x1 - 17e-9*x2 + 4*x3 - 13999999.999999983;
            e.. -3e-6*x0 - 1e-9*x1 + 9e9*x2 - 5e-3*x3 =g= 8999999999.999999898;
            model m/all/; option mip=highs, optcr=0.1; solve m using mip max z;";
        assert_ne!(statuses(source), [1]);
    }

    #[test]
    fn an_infeasible_node_with_unbounded_columns_is_proven_exactly() {
        // Lot sizes: stock and production have no upper bound.
        for (n, seed) in [(8, 638075), (11, 37381), (12, 361284)] {
            let source = format!(
                "set i/1*{n}/; alias(i,j); parameter f(i),c(i),d(i); option seed={seed};
                 f(i)=uniform(50,500)*10000; c(i)=uniform(1,9)*10000; d(i)=uniform(5,30);
                 binary variable y(i); positive variables q(i),h(i); variable z;
                 equations o,l(i),e(i); o..z=e=sum(i,f(i)*y(i)+c(i)*q(i)+7000*h(i));
                 l(i)..q(i)=l=sum(j,d(j))*y(i); e(i)..h(i)=e=h(i-1)+q(i)-d(i);
                 model m/all/; option optcr=0.01; solve m using mip min z;"
            );
            assert_eq!(statuses(&source), [1], "{seed}");
        }
    }

    #[test]
    fn a_cycle_of_columns_without_a_bound_is_proven_infeasible() {
        // Tours without a cycle beside the first city. The orders u have
        // no upper bound, and only the exact prices of a cycle cancel.
        for seed in [1, 2, 3, 4, 5, 6] {
            let source = format!(
                "set i/1*5/; alias(i,j); parameter c(i,j); option seed={seed};
                 c(i,j)=uniformint(20,300); c(i,i)=1000; positive variable u(i);
                 binary variable x(i,j); variable z; equations o,a(i),b(j),s(i,j);
                 o..z=e=sum((i,j),c(i,j)*x(i,j)); a(i)..sum(j,x(i,j))=e=1;
                 b(j)..sum(i,x(i,j))=e=1;
                 s(i,j)$(ord(i)>1 and ord(j)>1 and ord(i)<>ord(j))..u(i)-u(j)+5*x(i,j)=l=4;
                 model m/all/; solve m using mip min z;"
            );
            assert_eq!(statuses(&source), [1], "{seed}");
        }
    }

    #[test]
    fn a_large_transport_model_without_enough_supply_is_infeasible() {
        // The flows have no upper bound, and there are too many of them for
        // the exact simplex method.
        for sense in ["l", "e"] {
            let source = format!(
                "set i/1*30/; alias(i,j); parameter a(i),b(i); option seed=2;
                 a(i)=uniformint(1,50); b(i)=uniformint(51,99); positive variable x(i,j);
                 variable z; equations o,s(i),d(j); o..z=e=sum((i,j),ord(i)*x(i,j));
                 s(i)..sum(j,x(i,j))={sense}=a(i); d(j)..sum(i,x(i,j))=e=b(j);
                 model m/all/; solve m using lp min z;"
            );
            assert_eq!(statuses(&source), [4], "{sense}");
        }
        // The collected coefficients are equal, the written ones are not:
        // feasible, although only for a very large x.
        let source = "variables x,y,z; equations o,e,f; o..z=e=0*x; e..(0.1+0.2)*x-y=e=0;
             f..0.30000000000000004*x-y=e=1; model m/all/; solve m using lp min z;";
        assert_ne!(statuses(source), [4]);
    }

    #[test]
    fn a_large_transport_model_with_irrational_data_is_infeasible() {
        // Every flow costs nothing in the proof, up to the rounding of the
        // written factor, and none has an upper bound.
        for (demand, more, expected) in [
            ("10.1", "", 4),
            ("10.1e8", "", 4),
            // A column that can grow for ever.
            ("10.1", "g.. w =g= 0.5*sqrt(2)*x('1','1');", 4),
            ("10", "", 1),
            ("9.99999", "", 1),
        ] {
            let unit = if demand.contains("e8") { "1e8" } else { "1" };
            let name = if more.is_empty() { "" } else { ",g" };
            let source = format!(
                "set i/1*30/; alias(i,j); parameter c(i,j); option seed=3; c(i,j)=uniform(1,9);
                 positive variables x(i,j),w; variable z; equations o,s(i),d(j){name};
                 o..z=e=sum((i,j),c(i,j)*x(i,j))+0*w; s(i)..sum(j,x(i,j))=l=10*{unit};
                 d(j)..exp(-0.07)*sum(i,x(i,j))=g=exp(-0.07)*{demand}; {more}
                 model m/all/; solve m using lp min z;"
            );
            assert_eq!(statuses(&source), [expected], "{demand} {more}");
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
