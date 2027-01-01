//! Independent challenge of external integer solutions. Large bounds
//! can hide an entire integer step. Conversely a switch reported as
//! almost zero may be carrying an appreciable flow. Re-solve with the
//! rounded switches fixed and without presolve before accepting either.
use super::{Certificate, Interface, branch, raw, simplex, small_problem};
use crate::arithmetic::compensated;
use crate::ast::Solve;
use crate::clock::Instant;
use crate::error::Result;
use crate::generate::Problem;
use crate::results::Solution;

const NEAR: f64 = 10_000.;

/// Mark continuous columns carrying a large constant into a discrete row.
fn large(p: &Problem) -> bool {
    let mut far: Vec<bool> = p
        .cols
        .iter()
        .map(|v| [v.lo, v.up].iter().any(|a| a.is_finite() && a.abs() > NEAR))
        .collect();
    for r in p.rows.iter().filter(|r| r.sense == "e") {
        let Some(a) = &r.affine else { continue };
        if r.rhs.abs() > NEAR * a.terms.values().map(|v| v.abs()).fold(0., f64::max) {
            for &j in a.terms.keys() {
                far[j] = true;
            }
        }
    }
    for r in p.rows.iter().filter(|r| r.sense != "n") {
        let Some(a) = &r.affine else { continue };
        if !a.terms.keys().any(|&j| p.cols[j].integer) {
            continue;
        }
        let (mut min, mut max) = (f64::INFINITY, 0f64);
        for (&j, c) in &a.terms {
            if far[j] {
                return true;
            }
            min = min.min(c.abs());
            max = max.max(c.abs());
        }
        if max > NEAR * min || r.rhs.abs() > NEAR * max {
            return true;
        }
    }
    false
}

struct Rounding {
    point: Vec<f64>,
    threshold: f64,
    suspect: bool,
}

impl Rounding {
    fn new(p: &Problem, x: &[f64]) -> Option<Self> {
        let mut moves: Vec<_> = p
            .cols
            .iter()
            .zip(x)
            .map(|(v, &a)| {
                if v.integer && a.round_ties_even() == 0. {
                    -a
                } else {
                    0.
                }
            })
            .collect();
        let mut threshold = 1e-6f64.max(1e-9 * x[0].abs());
        let mut definitions = vec![];
        let mut unit = f64::INFINITY;
        let mut fixed = 0.;
        let mut size = 0f64;
        for r in p.rows.iter().filter(|r| r.sense != "n") {
            let a = r.affine.as_ref()?;
            if let Some(&v) = a.terms.get(&0) {
                definitions.push((r, a, v));
                unit = unit.min(v.abs());
                size = size.max(
                    a.ordered()
                        .filter(|(j, _)| *j != 0)
                        .map(|(j, c)| (c * x[j]).abs())
                        .sum::<f64>()
                        / v.abs(),
                );
            } else if r.sense == "e" {
                let single = a
                    .ordered()
                    .filter(|(j, _)| !p.cols[*j].integer)
                    .map(|(_, c)| c.abs())
                    .reduce(f64::min)
                    .unwrap_or(1.);
                fixed += a
                    .ordered()
                    .filter(|(j, _)| p.cols[*j].integer)
                    .map(|(j, c)| (c * x[j]).abs())
                    .sum::<f64>()
                    / single;
            }
        }
        if let &[(r, a, v)] = definitions.as_slice()
            && r.sense == "e"
            && !p.cols[0].integer
        {
            moves[0] = -compensated(a.ordered().map(|(j, c)| c * moves[j])) / v;
            let terms = r.rhs.abs() + a.ordered().map(|(j, c)| (c * x[j]).abs()).sum::<f64>();
            threshold = 1e-6f64
                .max(1e-9 * (x[0] - r.rhs / v).abs())
                .max(4e-15 * terms / v.abs());
        }
        let relative = p.options.get("optcr").copied().unwrap_or(1e-6);
        threshold = threshold
            .max(p.options.get("optca").copied().unwrap_or(1e-9))
            .max(relative * x[0].abs());
        let material = threshold.max(relative * size.max(fixed / unit));
        let point: Vec<_> = p
            .cols
            .iter()
            .zip(x)
            .zip(&moves)
            .map(|((v, &a), &d)| {
                if v.integer {
                    a.round_ties_even() + 0.
                } else {
                    a + d
                }
            })
            .collect();
        let suspect = moves[0].abs() > material || !fits(p, &point, &moves)?;
        Some(Self {
            point,
            threshold,
            suspect,
        })
    }
}

fn fits(p: &Problem, x: &[f64], moves: &[f64]) -> Option<bool> {
    let zero = p
        .cols
        .iter()
        .enumerate()
        .any(|(j, v)| v.integer && x[j] == 0.);
    for (j, v) in p.cols.iter().enumerate() {
        if v.integer && moves[j] != 0. && !(v.lo..=v.up).contains(&x[j]) {
            return Some(false);
        }
    }
    for r in p.rows.iter().filter(|r| r.sense != "n") {
        let a = r.affine.as_ref()?;
        let shift = compensated(a.ordered().map(|(j, c)| c * moves[j]));
        let discrete = a.terms.keys().all(|&j| p.cols[j].integer);
        if shift == 0. && !discrete {
            let missing =
                zero && r.rhs != 0. && r.rhs.abs() <= 1e-6 && a.terms.keys().all(|&j| x[j] == 0.);
            if !missing {
                let capacity = a
                    .ordered()
                    .filter(|(j, _)| p.cols[*j].integer && x[*j] == 0.)
                    .map(|(_, v)| v.abs())
                    .fold(0., f64::max);
                if capacity == 0.
                    || !a
                        .ordered()
                        .any(|(j, v)| !p.cols[j].integer && NEAR * v.abs() <= capacity)
                {
                    continue;
                }
            }
        }
        let error = compensated(std::iter::once(-r.rhs).chain(a.ordered().map(|(j, c)| c * x[j])));
        if r.sense == "l" && error <= 0.
            || r.sense == "g" && error >= 0.
            || error.abs() <= 1e-15 * a.ordered().map(|(j, c)| (c * x[j]).abs()).sum::<f64>()
        {
            continue;
        }
        let size = r.rhs.abs()
            + a.ordered()
                .filter(|(j, _)| !p.cols[*j].integer)
                .map(|(j, c)| (c * x[j]).abs())
                .sum::<f64>();
        let limit = if discrete { 1e-6 } else { 1e-6 * size.max(1.) };
        let violation = if shift == 0. || discrete {
            error.abs()
        } else {
            error.abs().min(shift.abs())
        };
        if violation > limit.min(1e-3 * size) {
            return Some(false);
        }
    }
    Some(true)
}

/// A discarded challenger must cost neither nodes nor iterations in
/// the public record. The remaining limits still apply to every attempt.
struct Budget {
    start: Instant,
    seconds: f64,
    nodes: i64,
    iterations: i32,
    interrupted: Option<u8>,
    node_limit: bool,
}
impl Budget {
    fn attempt(
        &mut self,
        mut p: Problem,
        s: &Solve,
        seconds: f64,
        builtin: bool,
    ) -> Option<Solution> {
        let left = (self.seconds - self.start.elapsed().as_secs_f64()).min(seconds);
        let nodes = p.options.get("nodlim").copied().unwrap_or(10000.) as i64 - self.nodes;
        let integer = p.cols.iter().any(|v| v.integer);
        if left <= 0. || integer && nodes <= 0 {
            self.interrupted = Some(3);
            self.node_limit = left > 0.;
            return None;
        }
        if let Some(n) = p.options.get_mut("iterlim") {
            *n -= self.iterations as f64;
            if *n <= 0. {
                self.interrupted = Some(2);
                return None;
            }
        }
        p.options.insert("reslim".into(), left);
        if integer {
            p.options.insert("nodlim".into(), nodes as f64);
        }
        let out = if builtin {
            branch::solve(&p, s)
        } else {
            raw(&p, s, Interface::Highs)
        }
        .ok()?;
        if matches!(out.solve_status, 2 | 3) {
            self.interrupted = Some(out.solve_status);
            self.node_limit = out.node_limit;
        }
        self.nodes = self.nodes.saturating_add(out.nodes);
        self.iterations = self.iterations.saturating_add(out.iterations);
        Some(out)
    }
}

fn point(p: &Problem, cert: &Certificate, out: &Solution, strict: bool) -> Option<Vec<f64>> {
    if !matches!(out.model_status, 1 | 8)
        || out.primal.len() != p.cols.len()
        || !out.primal.iter().all(|v| v.is_finite())
    {
        return None;
    }
    let x: Vec<_> = p
        .cols
        .iter()
        .zip(&out.primal)
        .map(|(v, a)| {
            if v.integer {
                a.round_ties_even() + 0.
            } else {
                a.min(v.up).max(v.lo)
            }
        })
        .collect();
    if strict {
        cert.exact_point(&x)
    } else {
        simplex::feasible(p, &x, 1e-6, true)?.then_some(x)
    }
}

pub(super) fn check(p: &Problem, s: &Solve, mut out: Solution, start: Instant) -> Result<Solution> {
    let seconds = p.options.get("reslim").copied().unwrap_or(60.);
    let spent = start.elapsed().as_secs_f64();
    if spent >= seconds || out.primal.len() != p.cols.len() || p.cols.is_empty() {
        return Ok(out);
    }
    let Some(test) = Rounding::new(p, &out.primal) else {
        return Ok(out);
    };
    // A point inside the solver's tolerance can still miss the model by
    // more than an integer solution may. It cannot be reported as an
    // optimum, so look for the best point that does satisfy the rows.
    let invalid = crate::proof::verify_export(p, &out, s.maximize, s.line).is_err();
    let wide = large(p);
    if !test.suspect && !wide && !invalid {
        return Ok(out);
    }
    let value = out.primal[0];
    let Some(cert) = Certificate::new(p, s.maximize, value) else {
        return Ok(out);
    };
    let small = small_problem(p);
    let mut budget = Budget {
        start,
        seconds,
        nodes: out.nodes,
        iterations: out.iterations,
        interrupted: None,
        node_limit: out.node_limit,
    };
    let sign = if s.maximize { -1. } else { 1. };
    let mut fake = test.suspect || invalid;
    let disputed = fake
        && small
        && p.cols
            .iter()
            .enumerate()
            .all(|(j, v)| !v.integer || out.primal[j] == test.point[j]);
    let mut best: Option<Vec<f64>> = None;
    if fake {
        let mut fixed = p.clone();
        for (v, &a) in fixed.cols.iter_mut().zip(&test.point) {
            if v.integer {
                v.integer = false;
                v.lo = a;
                v.up = a;
            }
        }
        let fixed_proof = Certificate::new(&fixed, s.maximize, value);
        if let Some(other) = budget.attempt(fixed, s, seconds, false) {
            best = point(p, &cert, &other, disputed);
            fake = invalid
                || if let Some(x) = &best {
                    (x[0] - value).abs() > test.threshold
                } else {
                    other.model_status != 1 && fixed_proof.is_some_and(|c| c.infeasible())
                };
        }
    }
    if (wide || invalid)
        && opengams_native::HAS_HIGHS
        && let Some(mut narrowed) = cert.narrowed(p)
    {
        narrowed.options.insert("_without_presolve".into(), 1.);
        narrowed.options.insert("optca".into(), 0.);
        narrowed.options.insert("optcr".into(), 0.);
        if let Some(other) = budget.attempt(narrowed, s, (2. * spent).max(1.), false)
            && other
                .objective
                .is_some_and(|z| fake || sign * (value - z) > test.threshold)
            && let Some(x) = point(p, &cert, &other, true)
            && best.as_ref().is_none_or(|y| sign * (y[0] - x[0]) > 0.)
        {
            best = Some(x);
        }
    }
    let unchanged = !fake
        && best
            .as_ref()
            .is_none_or(|x| sign * (value - x[0]) <= test.threshold);
    if unchanged && !disputed {
        return Ok(out);
    }
    let mut proven = false;
    if small {
        let mut strict = p.clone();
        strict.options.insert("optca".into(), 0.);
        strict.options.insert("optcr".into(), 0.);
        if invalid {
            strict.options.insert("_settle_nodes".into(), 1.);
        }
        if let Some(other) = budget.attempt(strict, s, 1., true)
            && let Some(x) = point(p, &cert, &other, !fake)
            && (other.model_status == 1 || best.as_ref().is_none_or(|y| sign * (y[0] - x[0]) >= 0.))
        {
            proven = other.model_status == 1 && other.objective == Some(x[0]);
            best = Some(x);
        }
    }
    if unchanged && (!proven || best.as_ref().is_none_or(|x| (x[0] - value).abs() <= 1e-9)) {
        return Ok(out);
    }
    if start.elapsed().as_secs_f64() >= seconds {
        budget.interrupted = Some(3);
        budget.node_limit = false;
    }
    out.node_limit = budget.node_limit;
    out.nodes = budget.nodes;
    out.iterations = budget.iterations;
    let Some(x) = best else {
        return Ok(Solution {
            solver: out.solver,
            solve_status: budget.interrupted.unwrap_or(4),
            model_status: 14,
            iterations: out.iterations,
            nodes: out.nodes,
            node_limit: out.node_limit,
            ..Default::default()
        });
    };
    out.model_status = if proven { 1 } else { 8 };
    out.solve_status = if proven {
        1
    } else {
        budget.interrupted.unwrap_or(1)
    };
    out.objective = Some(x[0]);
    out.bound = proven.then_some(x[0]);
    out.gap = proven.then_some(0.);
    out.levels = super::simplex::levels(p, &x).ok_or_else(|| {
        crate::error::Diagnostic::gap(s.line, "cannot recover integer activities")
    })?;
    out.primal = x;
    out.duals.clear();
    out.reduced.clear();
    if crate::proof::changed(p, &out.primal)?
        || crate::proof::verify_export(p, &out, s.maximize, s.line).is_err()
    {
        super::unproven(&mut out);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;

    #[test]
    fn large_bounds_do_not_hide_an_integer_step() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "integer variables n,k; variable z; equations o,d,c; n.lo=-1e7; n.up=1e7; k.lo=-1e7; k.up=1e7; o..z=e=4*n+6*k;d..n=g=5;c..k=g=4;model m/all/;solve m using mip min z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 1, "{out}");
        assert_eq!(record["primal"], json!([44., 5., 4.]));
        assert_eq!(record["best_bound"], 44.);
    }

    #[test]
    fn a_replacement_must_meet_the_original_limits_and_export_checks() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "integer variable y; positive variables x,u; variable z;
            equations o,d,c; x.up=1e10; u.up=1e10; y.up=1e10;
            o..z=e=y+0.01*x+5*u; d..x+u=g=1; c..x=l=1e6*y;
            model m/all/; option mip=scipy; m.nodlim=1; solve m using mip min z;";
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 8, "{r}");
        assert_eq!(r["solve_status"], 3);
        assert_eq!(r["primal"], json!([5., 0., 0., 1.]));
        assert_eq!(r["best_bound"], json!(null));
    }

    #[test]
    fn an_invalid_discrete_point_is_replaced_within_the_limits() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "binary variable y; positive variable x; variable z; equations o,d,c;
            o..z=e=59*y+x; d..x=g=5e-4; c..x=l=1e6*y; model m/all/;
            option mip=highs; m.nodlim=1; solve m using mip min z;";
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 8, "{r}");
        assert_eq!(r["solve_status"], 3);
        assert_eq!(r["primal"], json!([59.0005, 1., 0.0005]));
        assert_eq!(r["best_bound"], json!(null));
    }

    #[test]
    fn a_threshold_missed_within_the_tolerance_takes_the_next_integer() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        for solver in ["bnb", "highs", "scipy"] {
            for (text, best) in [
                ("o..z=e=y; d..y=g=1000.0000005;", 1001.),
                ("o..z=e=y; d..y-x=g=1000.0000005;", 1001.),
                // Exactly balanced as written, but not in binary.
                (
                    "o..z=e=y; d..10000000000.9*y+20000000000.5*w=e=30000000001.4*w;",
                    1.,
                ),
            ] {
                let out = run(&Job {
                    source: format!(
                        "integer variables y,w; positive variable x; variable z; equations o,d;
                        y.up=1e7; x.up=1e7; w.lo=1; w.up=1; {text} model m/all/;
                        option mip={solver}; solve m using mip min z;"
                    ),
                    ..Job::default()
                });
                let r = &out["solves"][0];
                assert_eq!(r["model_status"], 1, "{solver} {text} {r}");
                // The objective column keeps the last bit of the simplex.
                for value in ["objective", "best_bound"] {
                    let error = (r[value].as_f64().unwrap() - best).abs();
                    assert!(error <= 1e-12, "{solver} {text} {r}");
                }
            }
        }
    }

    #[test]
    fn small_switch_cannot_carry_flow_for_free() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "positive variables x,u; binary variable y; variable z; equations o,d,c; o..z=e=59*y+2.3*x+2e5*u;d..x+u=g=5e-4; c..x=l=1e6*y;model m/all/; solve m using mip min z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 1, "{out}");
        assert_eq!(record["primal"], json!([59.00115, 1., 0.0005, 0.]));
    }
}
