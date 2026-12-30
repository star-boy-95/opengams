//! Prove a claim for the rows as written, with irrational coefficients in
//! intervals. HiGHS solves the linear relaxations, and only the bounds and
//! contradictions that follow from its prices for every coefficient count.
use super::{Interface, raw};
use crate::algebra::Affine;
use crate::ast::Solve;
use crate::generate::{Column, Problem};
use crate::proof::certificate::{Program, WrittenRow, limits, target, written_rows};
use crate::results::Solution;
use num_traits::ToPrimitive;
use std::time::Instant;

/// Whether no feasible point is better than claimed, or none exists at
/// all. None if the search does not settle this within the limits.
pub(super) fn confirms(
    p: &Problem,
    s: &Solve,
    claim: &Solution,
    nodes: usize,
    until: Instant,
) -> Option<()> {
    let goal = if matches!(claim.model_status, 4 | 10) {
        None
    } else {
        Some(target(p, s.maximize, claim)?.to_f64()?.next_up())
    };
    let mut node = p.clone();
    for v in &mut node.cols {
        v.integer = false;
    }
    let mut program = Program::new(written_rows(p)?, limits(&p.cols)?, s.maximize)?;
    let lp = Solve {
        kind: "lp".into(),
        ..s.clone()
    };
    let mut open = vec![node.cols.clone()];
    for _ in 0..nodes {
        let Some(cols) = open.pop() else {
            return Some(());
        };
        if Instant::now() >= until {
            return None;
        }
        node.cols = cols;
        let out = raw(&node, &lp, Interface::Highs).ok()?;
        match out.model_status {
            4 => {
                infeasible(&node, s)?;
                continue;
            }
            1 => (),
            _ => return None,
        }
        let goal = goal?;
        program.limit(limits(&node.cols)?);
        if program.lower_bound(&out.duals).is_some_and(|b| b >= goal) {
            continue;
        }
        let (j, x) = p
            .cols
            .iter()
            .zip(&out.primal)
            .enumerate()
            .filter(|(_, (v, x))| v.integer && (*x - x.round()).abs() > 1e-6)
            .map(|(j, (_, &x))| (j, x))
            .max_by(|(_, a), (_, b)| {
                let distance = |x: &f64| (x - x.round()).abs();
                distance(a).total_cmp(&distance(b))
            })?;
        let mut above = node.cols.clone();
        above[j].lo = x.ceil();
        let mut below = node.cols.clone();
        below[j].up = x.floor();
        open.extend([above, below]);
    }
    open.is_empty().then_some(())
}

/// Every point violates some row: the least sum of all violations is
/// certainly positive.
pub(super) fn infeasible(p: &Problem, s: &Solve) -> Option<()> {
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
    let out = raw(&trial, &search, Interface::Highs).ok()?;
    if out.model_status != 1 {
        return None;
    }
    let program = Program::new(written, limits(&trial.cols)?, false)?;
    (program.lower_bound(&out.duals)? > 0.).then_some(())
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
    fn ordinary_irrational_coefficients_keep_their_verdicts() {
        let model = |columns: &str, sense: &str, kind: &str| {
            format!(
                "Set i /i1*i30/; Alias(i,j); {columns} Variables x(i); Variable z; Equations obj, eq(i);
                 obj.. z =e= sum(i, exp(-0.05*ord(i))*x(i));
                 eq(i).. 10*x(i) + sum(j, 0.1*sqrt(ord(i) + ord(j))*x(j)) {sense} ord(i);
                 Model m /all/; Solve m using {kind} z;"
            )
        };
        for (columns, sense, kind, expected) in [
            ("Free", "=e=", "lp min", 1),
            ("Free", "=g=", "lp min", 1),
            ("Free", "=g=", "lp max", 3),
            ("Positive", "=l=", "lp max", 1),
            ("Integer", "=l=", "mip max", 1),
            ("Integer", "=g=", "mip max", 1),
        ] {
            let source = model(columns, sense, kind);
            let found = statuses(&source);
            // An integer column has the default upper bound 100.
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
