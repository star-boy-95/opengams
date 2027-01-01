//! Constrained nonlinear systems. The built-in solver works in the
//! space of free variables and equality rows. A root of that system
//! still has to satisfy the bounds and all inequalities of the model.
use super::between::{self, Between};
use super::{Candidate, System, TOL, newton};
use crate::algebra::Step;
use crate::ast::Solve;
use crate::error::{Result, decided};
use crate::generate::{Problem, Row, residual::ulp};
use crate::results::Solution;
use std::collections::BTreeMap;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Verdict {
    Solved,
    Violated,
    UnverifiedSlope,
    Uncertain,
    Undefined,
}

pub(super) fn solved(p: &Problem, x: &[f64]) -> Result<bool> {
    Ok(check(p, x)? == Verdict::Solved)
}

/// Check feasibility of `x` when `from` has already passed `solved(p, from)`,
/// skipping rows whose referenced columns are bit-identical between `from` and `x`.
pub(super) fn solved_from(p: &Problem, from: &[f64], x: &[f64]) -> Result<bool> {
    let mut step = Refinement { from, rough: true };
    Ok(check_rows(p, x, Some(&mut step), None)? == Verdict::Solved)
}

/// Single-pass check for both CNS feasibility and non-roughness (used by `level::accepted`).
pub(super) fn solved_and_smooth(p: &Problem, x: &[f64]) -> Result<bool> {
    let mut rough = false;
    Ok(check_rows(p, x, None, Some(&mut rough))? == Verdict::Solved && !rough)
}

/// What a step of the columns to the next number changes, and what floats
/// do not show of the residual.
pub(crate) fn last_digit(
    p: &Problem,
    r: &Row,
    x: &[f64],
    slopes: &BTreeMap<usize, f64>,
    range: [f64; 2],
) -> f64 {
    slopes
        .iter()
        .filter(|(j, _)| p.cols[**j].lo != p.cols[**j].up)
        .map(|(&j, g)| g.abs() * ulp(x[j]))
        .sum::<f64>()
        + r.hidden(x, range)
}

/// The point if it is a solution, or the solution beside it that only
/// rounding keeps it from.
pub(super) fn settled(p: &Problem, x: &[f64], line: usize, near: f64) -> Option<Between> {
    between::settled(p, x, line, near, TOL, |p, x| solved(p, x).unwrap_or(false))
}

fn hidden(p: &Problem, x: &[f64], line: usize, near: f64) -> Option<Between> {
    between::hidden(p, x, line, near, TOL, |p, x| solved(p, x).unwrap_or(false))
}

fn check(p: &Problem, x: &[f64]) -> Result<Verdict> {
    check_rows(p, x, None, None)
}

/// The starting point has already passed this same check. Reuse its
/// verdict only for a row whose inputs have not changed at all.
struct Refinement<'a> {
    from: &'a [f64],
    rough: bool,
}

impl Refinement<'_> {
    fn unchanged(&self, row: &crate::generate::Row, x: &[f64]) -> bool {
        let same = |j: usize| j < x.len() && self.from[j].to_bits() == x[j].to_bits();
        row.expression
            .iter()
            .chain(&row.folded)
            .all(|step| !matches!(*step, Step::Column(j) if !same(j)))
            && row
                .affine
                .as_ref()
                .is_none_or(|a| a.terms.keys().all(|&j| same(j)))
    }
}

fn check_rows(
    p: &Problem,
    x: &[f64],
    mut refinement: Option<&mut Refinement<'_>>,
    mut smooth_rough: Option<&mut bool>,
) -> Result<Verdict> {
    let tiny = (refinement.is_some() || smooth_rough.is_some()) && newton::coarse(p, x);
    if x.len() != p.cols.len() || !x.iter().all(|v| v.is_finite()) {
        return Ok(Verdict::Undefined);
    }
    if p.cols
        .iter()
        .zip(x)
        .any(|(v, &a)| (v.lo - a).max(a - v.up) > TOL)
    {
        return Ok(Verdict::Violated);
    }
    let free = |j: usize| p.cols[j].lo != p.cols[j].up;
    let wide = |j: usize, g: f64| g.abs() * TOL.max(1e-9 * x[j].abs());
    let allowed_of = |terms: &BTreeMap<usize, f64>| {
        let moves = terms.iter().any(|(&j, g)| free(j) && *g != 0.);
        let counts = terms.iter().filter(|(j, _)| !moves || free(**j));
        let widest = counts.fold(0f64, |m, (&j, &g)| m.max(wide(j, g)));
        // No level can remove the rounding of a fixed term.
        let fixed = terms.iter().filter(|(j, _)| moves && !free(**j));
        let rounding: f64 = fixed.map(|(&j, g)| f64::EPSILON * (g * x[j]).abs()).sum();
        if widest > 0. {
            TOL.min(widest + rounding)
        } else {
            TOL
        }
    };
    let mut verdict = Verdict::Solved;
    for r in &p.rows {
        if r.sense == "n" {
            // A free inequality still has a domain. A singular derivative
            // alone (for example sqrt(0)) does not make its value undefined.
            // Generation can have certified or deferred a constant row
            // using bounds of columns that are no longer in the solver.
            // Only definedness remains to check here. Decisions::solve
            // restores the sense and vetoes an undecided optimum.
            if (r.interval(x).is_none() && !crate::proof::defined_affine(&r.expression))
                || (r.affine.is_none() && crate::tape::enclosure::original(&r.folded, x).is_none())
            {
                if r.affine.is_none()
                    && crate::algebra::activity::value(&r.folded, x, r.line).is_err()
                {
                    return Ok(Verdict::Undefined);
                }
                return Ok(Verdict::Uncertain);
            }
            continue;
        }
        if let Some(step) = &refinement
            && (!tiny || step.rough || r.sense != "e")
            && step.unchanged(r, x)
        {
            continue;
        }
        let need_rough = tiny
            && r.sense == "e"
            && (refinement.as_ref().is_some_and(|s| !s.rough)
                || smooth_rough.as_ref().is_some_and(|r| !**r));
        // Sound IEEE-754 outward-interval fast path: since every included op
        // (`+`, `-`, `*`, `/`, `sqr`, `sqrt`, `abs`, `min`, `max`, plus proved
        // range-reduced `pow`, `exp`, `log`) is rounded strictly outward and
        // rejects `Step::Absent`, `[lo_exact, hi_exact] ⊆ [lo, hi]`, and every
        // slope is bounded toward zero, so passing here mathematically implies
        // passing 448-bit MPFR. Avoids allocating a gradient `BTreeMap` via
        // `r.evaluate(x)` when the fast path certifies the row directly.
        let mut cached_at = None;
        if let Some(passed) = crate::mcp::gradient::with_enclosure(r, x, |[lo, hi], grad_terms| {
            let holds_fast =
                |tol: f64| (r.sense == "l" || lo >= -tol) && (r.sense == "g" || hi <= tol);
            let defined_ok = if need_rough {
                let Some(at) = r.evaluate(x) else {
                    return Some(Err(Verdict::Undefined));
                };
                let ok = !newton::rough_upper_bound(x, &at, [lo, hi]);
                cached_at = Some(at);
                if !ok {
                    return None;
                }
                true
            } else if r.affine.is_some() {
                r.affine
                    .as_ref()
                    .and_then(|a| a.value(x))
                    .is_some_and(f64::is_finite)
            } else if crate::mcp::gradient::value_enclosure(&r.folded, x).is_some() {
                // `value_enclosure` already proved every op in `r.folded` strictly inside its smooth domain.
                true
            } else {
                let Some(at) = r.evaluate(x) else {
                    return Some(Err(Verdict::Undefined));
                };
                cached_at = Some(at);
                true
            };
            if !defined_ok {
                return Some(Err(Verdict::Undefined));
            }
            if holds_fast(0.) {
                return Some(Ok(()));
            }
            let flat = grad_terms.iter().all(|&(_, g)| g == 0.);
            let lim = if crate::mcp::certificate::constant(p, &r.expression) {
                TOL
            } else if flat {
                let at = match &cached_at {
                    Some(at) => at,
                    None => match r.evaluate(x) {
                        Some(at) => cached_at.insert(at),
                        None => return Some(Err(Verdict::Undefined)),
                    },
                };
                if !at.gradient.is_empty() { 0. } else { TOL }
            } else {
                let moves = grad_terms.iter().any(|&(j, g)| free(j) && g != 0.);
                let widest = grad_terms
                    .iter()
                    .filter(|&&(j, _)| !moves || free(j))
                    .fold(0f64, |m, &(j, g)| m.max(wide(j, g)));
                let rounding: f64 = grad_terms
                    .iter()
                    .filter(|&&(j, _)| moves && !free(j))
                    .map(|&(j, g)| f64::EPSILON * (g * x[j]).abs())
                    .sum();
                if widest > 0. {
                    TOL.min(widest + rounding)
                } else {
                    TOL
                }
            };
            holds_fast(lim).then_some(Ok(()))
        }) && let Some(outcome) = passed
        {
            match outcome {
                Ok(()) => continue,
                Err(v) => return Ok(v),
            }
        }
        let Some(at) = cached_at.or_else(|| r.evaluate(x)) else {
            return Ok(Verdict::Undefined);
        };
        // Only the interval of the equation as written judges a root. A
        // large cancelled offset can leave the solver's reported activity
        // far from zero.
        let Some([lo, hi]) = crate::proof::written_range(p, r, x) else {
            return Ok(Verdict::Uncertain);
        };
        if let Some(rough_flag) = &mut smooth_rough
            && tiny
            && r.sense == "e"
            && !**rough_flag
            && let Some(all) = r.with_all_slopes(x, |_| {})
        {
            **rough_flag = newton::rough_row(x, &all, [lo, hi]);
        }
        if let Some(step) = &mut refinement {
            // The separate roughness check needs the very same values
            // and written bounds, even for an unchanged equation.
            if tiny && r.sense == "e" && !step.rough {
                step.rough = newton::rough_row(x, &at, [lo, hi]);
            }
            if step.unchanged(r, x) {
                continue;
            }
        }
        let holds = |tol: f64| (r.sense == "l" || lo >= -tol) && (r.sense == "g" || hi <= tol);
        if holds(0.) {
            continue;
        }
        let Some(mut grad) = crate::mcp::gradient::slopes(r, x) else {
            return Ok(Verdict::UnverifiedSlope);
        };
        let seen = allowed_of(&at.gradient);
        // Only a slope of the written row widens the tolerance, and only up
        // to the absolute one.
        let sure = grad.terms.iter().filter(|(j, _)| !grad.unsure.contains(j));
        let mut most = sure
            .filter(|(j, _)| free(**j))
            .fold(0f64, |m, (&j, &g)| m.max(wide(j, g)));
        for j in grad.unsure.clone() {
            if most < TOL && wide(j, grad.terms[&j]) > most {
                grad.settle(r, x, j);
                if free(j) {
                    most = most.max(wide(j, grad.terms[&j]));
                }
            }
        }
        let last = last_digit(p, r, x, &grad.terms, [lo, hi]);
        // Preserve the absolute check for genuine constants and flat
        // points. A spurious nonzero solver slope cannot invoke it.
        let flat = grad.terms.values().all(|g| *g == 0.);
        let allowed = if crate::mcp::certificate::constant(p, &r.expression) {
            // The slope of a fixed column says nothing about the residual.
            TOL
        } else if flat && !at.gradient.is_empty() {
            0.
        } else {
            allowed_of(&grad.terms)
        };
        if !holds(allowed) {
            // The solver converged on a slope that the row as written does
            // not have.
            if holds(seen) || holds(TOL) && crate::mcp::gradient::misled_by(p, r, x) {
                return Ok(Verdict::UnverifiedSlope);
            }
            let disjoint = (r.sense != "l" && hi < -allowed) || (r.sense != "g" && lo > allowed);
            if disjoint && !holds(allowed + last) {
                return Ok(Verdict::Violated);
            }
            verdict = Verdict::Uncertain;
        }
    }
    Ok(verdict)
}

/// Move a solution closer to the exact one, if the check is too coarse for
/// the units of the model. Without one the verdict is withheld.
fn refine(p: &Problem, line: usize, result: &mut Solution) {
    let x = &result.primal;
    if !newton::coarse(p, x) {
        return;
    }
    let rows = || p.rows.iter().filter(|r| r.sense == "e");
    let mut start = x.clone();
    for (x, v) in start.iter_mut().zip(&p.cols) {
        *x = x.max(v.lo).min(v.up);
    }
    let mut step = Refinement {
        from: x,
        rough: false,
    };
    let rough = if let Some((root, steps)) = newton::beside(p, rows(), line, start, x) {
        if matches!(
            check_rows(p, &root, Some(&mut step), None),
            Ok(Verdict::Solved)
        ) {
            let rough = step.rough;
            result.primal = root;
            result.iterations = result.iterations.saturating_add(steps);
            rough
        } else {
            newton::rough(p, &result.primal, rows())
        }
    } else {
        newton::rough(p, &result.primal, rows())
    };
    if rough {
        (result.model_status, result.solve_status) = (7, 4);
        result.message = newton::ROUGH.into();
    }
}

/// Whether the equations have other solutions beside this one, as where one of
/// them is there twice. That it is outside the bounds then says nothing about
/// the others.
fn leaves_open(p: &Problem, x: &[f64]) -> bool {
    let free: Vec<_> = (0..x.len())
        .filter(|&j| p.cols[j].lo < p.cols[j].up)
        .collect();
    let equations = p.rows.iter().filter(|r| r.sense == "e");
    let slopes = equations.map(|r| {
        let at = r.with_all_slopes(x, |_| {})?;
        let each = at.gradient.iter().filter(|(_, g)| **g != 0.);
        Some(each.map(|(&j, &g)| (j, g)).collect::<Vec<_>>())
    });
    let Some(mut slopes) = slopes.collect::<Option<Vec<_>>>() else {
        return true;
    };
    slopes.retain(|row| !row.is_empty());
    let started = crate::clock::Instant::now();
    let in_time = || started.elapsed().as_secs_f64() < 5.;
    super::local::null_space(slopes, &free, in_time).is_none_or(|free| !free.is_empty())
}

pub(super) fn levels(p: &Problem, x: &[f64]) -> Vec<f64> {
    p.rows
        .iter()
        .map(|r| r.residual(x).map_or(crate::arithmetic::UNDF, |v| v + r.rhs))
        .collect()
}

pub(crate) fn builtin(p: &Problem, s: &Solve, remaining: Option<(i32, f64)>) -> Result<Solution> {
    let mut equations = Problem {
        mcp_columns: Vec::new(),
        branches: Vec::new(),
        held: Default::default(),
        omitted: p.omitted.clone(),
        cols: p.cols.clone(),
        rows: p.rows.iter().filter(|r| r.sense == "e").cloned().collect(),
        options: p.options.clone(),
        ipopt: p.ipopt.clone(),
        left_out: Vec::new(),
        known: Vec::new(),
        open: Default::default(),
        off: None,
    };
    if let Some((iterations, seconds)) = remaining {
        equations
            .options
            .insert("iterlim".into(), iterations as f64);
        equations.options.insert("reslim".into(), seconds);
    }
    for v in &mut equations.cols {
        if v.lo > v.up {
            return Ok(Solution {
                solver: "mcp".into(),
                model_status: 5,
                solve_status: 1,
                ..Default::default()
            });
        }
        if v.lo != v.up {
            v.initial = v.initial.max(v.lo).min(v.up);
            (v.lo, v.up) = (f64::NEG_INFINITY, f64::INFINITY);
        }
    }
    let mut result = crate::mcp::search(&equations, s, "mcp")?;
    result.duals.clear();
    result.reduced.clear();
    if result.model_status == 1 {
        (result.model_status, result.solve_status) = match check(p, &result.primal)? {
            Verdict::Solved => (16, 1),
            Verdict::Uncertain | Verdict::UnverifiedSlope => (7, 4),
            Verdict::Violated if leaves_open(p, &result.primal) => (7, 4),
            Verdict::Violated => (5, 1),
            Verdict::Undefined => (12, 5),
        };
        let at = (result.model_status != 16)
            .then(|| hidden(p, &result.primal, s.line, newton::NEAR))
            .flatten();
        if let Some(at) = at {
            (result.model_status, result.solve_status) = (16, 1);
            result.levels = at.levels(p);
            result.refined = at.refined();
            result.primal = at.x;
            return Ok(result);
        }
        if result.model_status == 16 {
            refine(p, s.line, &mut result);
        }
    }
    if !result.primal.is_empty() {
        result.levels = levels(p, &result.primal);
    }
    Ok(result)
}

pub(super) fn finish(
    p: &Problem,
    s: &Solve,
    session: &mut System,
    c: Candidate,
    automatic: bool,
) -> Result<Solution> {
    // Where rounding hides a solution, the search can end there with any
    // code: too small a step, a limit, or no way to a smaller residual.
    // The check of a large system takes a while, so it runs only once.
    let checked = check(p, &c.primal);
    if c.primal.len() == p.cols.len()
        && !matches!(checked, Ok(Verdict::Solved))
        && let Some(at) = hidden(p, &c.primal, s.line, newton::NEAR).filter(Between::refined)
    {
        return Ok(Solution {
            solver: "ipopt".into(),
            model_status: 16,
            solve_status: 1,
            iterations: session.iterations,
            levels: at.levels(p),
            refined: at.refined(),
            primal: at.x,
            ..Default::default()
        });
    }
    let (model_status, solve_status) = match c.status {
        0 | 1 | 6 => match checked? {
            Verdict::Solved => (16, 1),
            Verdict::UnverifiedSlope => (7, 4),
            _ if c.status == 1 => (7, 4),
            _ => (12, 4),
        },
        -1 => (12, 2),
        5 | -4 | -5 => (12, 3),
        -10 => (14, 6),
        -13 => (12, 5),
        2 => (5, 1),
        _ => (12, 4),
    };
    let mut iterations = session.iterations;
    let left = session.limit.iterations.saturating_sub(iterations);
    let seconds = session.remaining();
    if automatic
        && model_status != 16
        && solve_status != 3
        // Large systems get budgeted starts in restart::square instead of
        // repeating the original start with the size-limited MCP solver.
        && p.rows.len() <= super::local::SMALL
        && left > 0
        && seconds > 0.
        && let Some(mut next) = decided(builtin(p, s, Some((left, seconds))))?
    {
        iterations = iterations.saturating_add(next.iterations);
        if next.model_status == 16 {
            next.iterations = iterations;
            return Ok(next);
        }
    }
    let mut result = Solution {
        solver: "ipopt".into(),
        model_status,
        solve_status,
        iterations,
        ..Default::default()
    };
    if c.status == -10 {
        result.message = super::TOO_FEW.into();
    }
    if (solve_status != 5 || session.iterations != 0) && c.primal.iter().all(|v| v.is_finite()) {
        result.primal = c.primal;
        if model_status == 16 {
            refine(p, s.line, &mut result);
        }
        result.levels = levels(p, &result.primal);
    }
    if result.model_status == 5 {
        (result.model_status, result.solve_status) = session.infeasibility(p, &result.primal)?;
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};

    #[test]
    fn a_later_calculation_sees_the_refined_tiny_value() {
        if !opengams_native::precise::available() {
            return;
        }
        for row in ["x+y=e=100", "x=e=0", "1e5*x+y=e=100"] {
            let source = format!(
                "variables x,y; equations e,f; e..{row}; f..y=e=100;
                 x.l=1e-13; y.l=100; model m/all/; option cns=mcp; solve m using cns;"
            );
            let out = run(&Job {
                source,
                ..Job::default()
            });
            let solved = &out["solves"][0];
            assert_eq!(solved["model_status"], 16, "{solved}");
            assert!(
                solved["primal"][0].as_f64().unwrap().abs() < 1e-14,
                "{solved}"
            );
        }
    }

    /// The first system has the solution u = 3, v = 0, although the search,
    /// which does not know the bounds, ends at v = -1.5. The second has none.
    #[test]
    fn a_solution_outside_the_bounds_says_nothing_about_others() {
        for (equation, none) in [("u-v =e= x", false), ("u+v =e= 0", true)] {
            let source = format!(
                "variables x,u,v; equations a,b,f; a.. u-v =e= x; b.. {equation}; f.. x =e= 3;
                 u.lo=0; v.lo=0; model m/all/; option cns=mcp; solve m using cns;"
            );
            let out = run(&Job {
                source,
                ..Job::default()
            });
            assert_eq!(out["solves"][0]["model_status"] == 5, none, "{out}");
        }
    }

    #[test]
    fn nearly_parallel_tiny_equations_still_reach_their_solution() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        // Regular, but the second row differs from the first by 1e-6 only.
        // Damped steps hardly move along that direction and stay 1 % off.
        for (unit, off) in [("1e-7", 0.01), ("1e-6", 0.01), ("1e-7", 0.002)] {
            let source = format!(
                "variables p1,p2,q; equations e1,e2,e3; e1..{unit}*(4*p1+3*p2)=e={unit}*7;
                 e2..{unit}*(4*p1+3*(1+1e-6)*p2)=e={unit}*(7+3e-6); e3..q=e={unit}*p1;
                 p1.l=1+{off}; p2.l=1-{off}*4/3; q.l={unit}; model m/all/; solve m using cns;"
            );
            let out = run(&Job {
                source,
                ..Default::default()
            });
            let s = &out["solves"][0];
            assert_eq!(s["model_status"], 16, "{out}");
            let p1 = s["primal"][0].as_f64().unwrap();
            assert!((p1 - 1.).abs() < 1e-6, "{out}");
        }
    }

    /// Status and levels of a CNS.
    fn cns(source: &str) -> Option<(i64, Vec<f64>)> {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return None;
        }
        let out = run(&Job {
            source: format!("{source} solve m using cns;"),
            ..Default::default()
        });
        let s = &out["solves"][0];
        let levels = s["primal"].as_array()?.iter();
        let levels = levels.map(|v| v.as_f64().unwrap_or(0.)).collect();
        Some((s["model_status"].as_i64()?, levels))
    }

    #[test]
    fn a_large_quantity_does_not_widen_the_row_of_a_rate() {
        // The first asks for p = 1 and p = 1.1, the second has c = 2 only.
        let none =
            "variables p,q,r; equations a,b,c; p.l=1; q.l=1e9; r.l=1; p.lo=0.1; q.lo=1e3; r.lo=0.1;
            a.. p =e= 1; b.. 1e-5*p =e= 1.1e-5*(q/1e9)**0.01; c.. q*r =e= 1e9*r; model m/all/;";
        if let Some((status, x)) = cns(none) {
            assert_ne!(status, 16, "{x:?}");
        }
        let one = "variables c,q; equations e,g; c.lo=1e-3; c.l=1.2; q.lo=1; q.l=1e9;
            e.. 2e-6/c =e= 1e-6*(q/1e9)**0.01; g.. q =e= 1e9; model m/all/;";
        if let Some((status, x)) = cns(one) {
            assert!(status == 16 && (x[0] - 2.).abs() < 1e-6, "{status} {x:?}");
        }
    }

    #[test]
    fn a_fixed_shock_does_not_widen_its_row() {
        for (row, right) in [
            ("1e-9/c =e= 0.5e-9 + 0.01*s", 2.),
            ("1e-6/c =e= 0.5e-6 + s", 2.),
            ("1e-7*c =e= 2e-7*c**0.3 + s", 2f64.powf(1. / 0.7)),
        ] {
            let source = format!(
                "variables c,s; equation e; s.fx=0; c.lo=1e-3; c.l=1.2; e.. {row}; model m/all/;"
            );
            if let Some((status, x)) = cns(&source) {
                assert!(
                    status == 16 && (x[0] - right).abs() < 1e-6,
                    "{row} {status} {x:?}"
                );
            }
        }
        // The rounding of a large fixed term is no miss of the equation.
        for level in ["0.1", "0.3", "0.7"] {
            let source = format!(
                "variables p,t; equation e; t.fx={level}; p.l=2;
                 e.. 1e-7*(p-1) + 1e6*t =e= 1e6*{level}; model m/all/;"
            );
            if let Some((status, x)) = cns(&source) {
                assert!(
                    status == 16 && (x[0] - 1.).abs() < 1e-3,
                    "{level} {status} {x:?}"
                );
            }
        }
    }

    #[test]
    fn recheck_bounds_and_remaining_inequalities() {
        for (restriction, expected) in [
            ("x.lo=0;", 16),
            ("x.up=1;", 5),
            ("x.lo=0; equation b; b..x=l=1;", 5),
        ] {
            let out = run(&Job {
                source: format!(
                    "variable x; equation e; e..x=e=2; {restriction} model m/all/; option cns=mcp; solve m using cns;"
                ),
                ..Default::default()
            });
            let record = &out["solves"][0];
            assert_eq!(record["model_status"], expected, "{out}");
            assert_eq!(record["solver"], "mcp");
            assert!(record["duals"].as_array().unwrap().is_empty());
            assert!(record["reduced_costs"].as_array().unwrap().is_empty());
        }
    }
    #[test]
    fn a_verdict_that_cannot_be_given_is_a_status_and_the_program_goes_on() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        // Armington demand at prices whose lower bounds rule out a solution.
        let out = run(&Job {
            source: "Set r /a,b/, g /x,m/; Alias (r,s); Parameter sig(g) /x 2, m 4/, d(g,r,s), t(g,r,s), th(g,r,s), w(g,r), mu(g,s), i0(s);
                d(g,r,s) = 10 + 5*ord(g)*ord(r) - 3*ord(s) + 20$sameas(r,s); w(g,r) = sum(s, d(g,r,s)); i0(s) = sum((g,r), d(g,r,s));
                th(g,r,s) = d(g,r,s)/sum(r.local, d(g,r,s)); mu(g,s) = sum(r, d(g,r,s))/i0(s); t(g,r,s) = 0; t(g,'b','a') = 0.3;
                Variables p(g,r), pc(g,s), inc(s), c(g,s), tb(s); Equations mk(g,r), cpi(g,s), bud(s), dem(g,s), num;
                cpi(g,s).. pc(g,s) =e= sum(r, th(g,r,s)*(p(g,r)*(1+t(g,r,s)))**(1-sig(g)))**(1/(1-sig(g)));
                dem(g,s).. pc(g,s)*c(g,s) =e= mu(g,s)*inc(s);
                bud(s)$(ord(s) = 1).. inc(s) =e= sum(g, p(g,s)*w(g,s)) + tb.l(s) + sum((g,r), t(g,r,s)*p(g,r)*th(g,r,s)*c(g,s)*(pc(g,s)/(p(g,r)*(1+t(g,r,s))))**sig(g));
                mk(g,r).. w(g,r) =e= sum(s, th(g,r,s)*c(g,s)*(pc(g,s)/(p(g,r)*(1+t(g,r,s))))**sig(g));
                num.. p('x','a') =e= 1; tb.l(s) = i0(s) - sum(g, w(g,s));
                p.lo(g,r) = 1; pc.lo(g,s) = .001; p.l(g,r) = 1; pc.l(g,s) = 1; inc.l(s) = i0(s); c.l(g,s) = mu(g,s)*i0(s);
                Model m /all/; solve m using cns; Scalar after; after = m.modelstat;"
                .into(),
            ..Default::default()
        });
        assert_eq!(
            out["solves"][0]["model_status"], 6,
            "{}",
            out["unsupported"]
        );
        assert_eq!(out["solves"][0]["solve_status"], 4);
        assert_eq!(out["state"]["params"]["after"]["records"][0][1], 6.);
    }
    #[test]
    fn a_failed_step_leaves_the_model_to_the_next_solver() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: "variables x,y,z; x.lo=-2;x.up=2;x.l=1.264;y.lo=0;y.l=1.302; equations e,o;
                e..max(y,x)=l=0.3; o..z=e=sqrt(y)+y/y; model m/all/; solve m using dnlp min z; scalar after; after=1;"
                .into(),
            ..Default::default()
        });
        assert!(out["unsupported"].is_null(), "{out}");
        assert_eq!(out["state"]["params"]["after"]["records"][0][1], 1.);
    }
    #[test]
    fn functions_without_a_written_slope_keep_their_verdict() {
        if !opengams_native::precise::available() {
            return;
        }
        let solve = |term: &str, kind: &str, start: f64| {
            let rows = if kind == "mcp" { "e.p" } else { "e" };
            let out = run(&Job {
                source: format!(
                    "positive variable p; equation e; p.l={start}; p.up=8;
                     e.. {term}=e=0; model m /{rows}/;
                     option {kind}=mcp; solve m using {kind};"
                ),
                ..Default::default()
            });
            let s = &out["solves"][0];
            (s["model_status"].as_u64(), s["primal"][0].as_f64())
        };
        for (kind, status) in [("mcp", 1), ("cns", 16)] {
            for term in [
                "max(p,0.5)-2",
                "log10(p)-log10(2)",
                "arctan(p)-arctan(2)",
                "errorf(p)-errorf(2)",
                "sinh(p)-sinh(2)",
                "gamma(p+1)-2",
                "0.3*signpower(p,1.5)-0.3*2**1.5",
            ] {
                let (model, value) = solve(term, kind, 1.5);
                assert_eq!(model, Some(status), "{kind} {term}");
                assert!((value.unwrap() - 2.).abs() < 1e-5, "{kind} {term}");
            }
            // The solution is p = 1, but binary64 sees another slope.
            for term in ["p", "sqr(p)", "arctan(p)*4/pi", "log2(1+p)", "max(p,0.1)"] {
                let source = format!("1e-8*({term}-1)+(1e16+1-1e16-1)*p");
                let (model, value) = solve(&source, kind, 0.5);
                assert!(
                    model == Some(7)
                        || model == Some(status) && (value.unwrap() - 1.).abs() <= 1e-5,
                    "{kind} {term} {model:?} {value:?}"
                );
            }
        }
    }
    #[test]
    fn both_solvers_share_the_iteration_budget() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        let source = "variable x; x.lo=-2;x.up=2;x.l=0.08271801336593487; equation e; e.. ((1+x)-1)/(-1.6452231070961885) =e= -1.6452231070961885; option iterlim=10; model m/all/; solve m using cns;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["solver"], "ipopt", "{out}");
        assert_eq!(out["solves"][0]["model_status"], 5);
        assert_eq!(out["state"]["models"]["m"]["results"]["iterusd"], 10.);
    }
}
