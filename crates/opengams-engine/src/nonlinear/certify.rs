//! Independent NLP certification gate (Phase 1, shadow & downgrade-only).
//!
//! Consumes ONLY the original, unreduced problem `p`, solve statement `s`,
//! and final post-processed primal vector `x` (after `results/bounds.rs` and
//! all solver reconstruction). Never reads solver tolerances, solver scaling
//! vectors, solver-chosen active sets, or solver-supplied dual multipliers.
//!
//! Downgrade-only contract: `2/1` may be downgraded to `7/4` (verified feasible,
//! nonoptimal/uncertified) or `6/4` (primal violated or indeterminate), and `7/4`
//! may be downgraded to `6/4` when primal feasibility is violated or indeterminate.
//!
//! A point the checks refuse gets a second look, see `certify`. It asks for more than
//! the first one and can only turn a refusal into a confirmation.
use super::local::inertia::{self, Factors};
use super::{Candidate, TOL, compile, shape};
use crate::algebra::Step;
use crate::arithmetic::{Op, compensated as sum};
use crate::ast::Solve;
use crate::clock::Instant;
use crate::generate::{Problem, Row};
use crate::proof::{RowLimits, constant_objective, defined_affine, uncertainty, written_range};
use crate::results::Solution;
use crate::tape::Program;
use crate::tape::enclosure::{self, Range};
use std::borrow::Cow;
use std::cell::Cell;
use std::collections::HashSet;
use std::fmt;
use std::fs::OpenOptions;
use std::io::Write;
use std::sync::Mutex;

/// Private token proving `certify` completed all verification gates.
#[derive(Debug)]
pub(crate) struct Certified(());

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum PrimalVerdict {
    VerifiedFeasible,
    Violated { row: Option<usize>, detail: String },
    Indeterminate { row: Option<usize>, detail: String },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum RejectReason {
    PrimalViolated(String),
    PrimalIndeterminate(String),
    InvalidCandidate(String),
    KinkInEnclosure(String),
    DualUnrecovered(String),
    MultiplierSign(String),
    Complementarity(String),
    DualStationarity(String),
    UnderflowOrAsymptote(String),
    CurvatureOrDescent(String),
    FlatUnchecked(String),
    NewtonStepOrAsymptote(String),
}

impl fmt::Display for RejectReason {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::PrimalViolated(s)
            | Self::PrimalIndeterminate(s)
            | Self::InvalidCandidate(s)
            | Self::KinkInEnclosure(s)
            | Self::DualUnrecovered(s)
            | Self::MultiplierSign(s)
            | Self::Complementarity(s)
            | Self::DualStationarity(s)
            | Self::UnderflowOrAsymptote(s)
            | Self::CurvatureOrDescent(s)
            | Self::FlatUnchecked(s)
            | Self::NewtonStepOrAsymptote(s) => f.write_str(s),
        }
    }
}

#[derive(Debug)]
pub(crate) enum CertVerdict {
    Certified(Certified),
    BudgetUnfinished(&'static str),
    FeasibleNonoptimal(RejectReason),
    Infeasible(RejectReason),
    Indeterminate(RejectReason),
}

const SOFT: f64 = 1e-9;
const NEAR: f64 = 1e-3;
const LSQ_REG: f64 = 1e-14;
const DUAL_REL_TOL: f64 = 1e-4;
const STEP_REL_TOL: f64 = 1e-3;
const COMP_REL_TOL: f64 = 1e-4;
const FACTOR_WORK_LIMIT: usize = 60_000_000;
/// Entries all pivots of `signed_multipliers` together may pass.
const SIGN_PIVOT_WORK: usize = 20_000_000;
/// Work of the search for a better point, in floating point operations: a few 10 ms.
const BESIDE_WORK: usize = 50_000_000;
const DENSE_LIMIT: usize = 500;
const DENSE_FLAT_LIMIT: usize = 2000;
const MAX_FLAT_DENSE: usize = 16;

static LOG_LOCK: Mutex<()> = Mutex::new(());

fn log_event(target: &str, line: &str) {
    let _guard = LOG_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    if target == "stderr" || target == "1" {
        let _ = writeln!(std::io::stderr(), "{line}");
    } else if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(target) {
        let _ = writeln!(file, "{line}");
    }
}

fn shadow_config() -> (Option<(String, bool)>, bool) {
    for (var, shadow_only) in [
        ("OPENGAMS_CERTIFY_SHADOW", true),
        ("OPENGAMS_CERTIFY_LOG", false),
    ] {
        if let Ok(val) = std::env::var(var)
            && !val.is_empty()
            && val != "0"
        {
            let (all, path) = val
                .strip_prefix("all:")
                .map_or((false, val.as_str()), |p| (true, p));
            return (Some((path.to_owned(), all)), shadow_only);
        }
    }
    (None, false)
}

/// Downgrade-only gate invoked after all solver post-processing and `results/bounds.rs`.
pub(crate) fn gate(p: &Problem, s: &Solve, result: &Solution) -> Option<Solution> {
    if !opengams_native::precise::available()
        || result.asked.is_some()
        || !matches!(
            s.kind.as_str(),
            "nlp" | "dnlp" | "qcp" | "rminlp" | "rmiqcp"
        )
        || result.solver == "clarabel"
        || !matches!(result.model_status, 2 | 7)
    {
        return None;
    }
    let (log_cfg, shadow_only) = shadow_config();
    let mut cert_unchecked: Option<&'static str> = None;
    let (after_ms, after_ss, label, detail) = if result.model_status == 2 {
        match certify(p, s, &result.primal) {
            CertVerdict::Certified(_) => (2, result.solve_status, "certified", None),
            CertVerdict::BudgetUnfinished(why) => {
                cert_unchecked = Some(why);
                (2, result.solve_status, "budget_unfinished", None)
            }
            CertVerdict::FeasibleNonoptimal(r) => {
                (7, 4, "feasible_nonoptimal", Some(r.to_string()))
            }
            CertVerdict::Infeasible(r) => (6, 4, "infeasible", Some(r.to_string())),
            CertVerdict::Indeterminate(r) => (6, 4, "indeterminate", Some(r.to_string())),
        }
    } else {
        match check_primal_for_intermediate(p, &result.primal) {
            PrimalVerdict::VerifiedFeasible => (7, result.solve_status, "verified_feasible", None),
            PrimalVerdict::Violated { detail, .. } => {
                (6, result.solve_status, "primal_violated", Some(detail))
            }
            PrimalVerdict::Indeterminate { .. } => {
                (7, result.solve_status, "primal_indeterminate", None)
            }
        }
    };
    let disagreed = after_ms != result.model_status;
    if let Some((target, all)) = log_cfg
        && (disagreed || all)
    {
        let rec = serde_json::json!({
            "model": s.name, "line": s.line, "kind": s.kind, "solver": result.solver,
            "before": [result.model_status, result.solve_status], "after": [after_ms, after_ss],
            "verdict": label, "reason": detail, "cols": p.cols.len(), "rows": p.rows.len(),
            "shadow_only": shadow_only,
        });
        log_event(&target, &rec.to_string());
    }
    if shadow_only {
        return None;
    }
    if !disagreed {
        if let Some(why) = cert_unchecked
            && result.unchecked.is_none()
        {
            let mut out = result.clone();
            out.unchecked = Some(why);
            return Some(out);
        }
        return None;
    }
    let mut out = result.clone();
    out.model_status = after_ms;
    out.solve_status = after_ss;
    if let Some(why) = detail {
        if out.silent() {
            out.message += out.ending();
        }
        if !out.message.is_empty() {
            out.message += "; ";
        }
        out.message += &why;
    }
    Some(out)
}

/// Primal check for an incoming unconfirmed `7`: judges the equation as written
/// in 448-bit MPFR (using strict scaled `RowLimits` on affine rows so scaled
/// violations like `2^-24*x = 0` at `x = 1` downgrade `7 -> 6`, while nonlinear
/// tangent points within `TOL` and folded binary64 disputes remain `7`).
fn check_primal_for_intermediate(p: &Problem, x: &[f64]) -> PrimalVerdict {
    if x.len() != p.cols.len() || x.iter().any(|v| !v.is_finite()) {
        return PrimalVerdict::Violated {
            row: None,
            detail: "candidate primal vector is missing or non-finite".into(),
        };
    }
    for (&a, v) in x.iter().zip(&p.cols) {
        if v.lo > v.up {
            return PrimalVerdict::Violated {
                row: None,
                detail: format!("conflicting bounds on {}", v.name),
            };
        }
        let limit = a.clamp(v.lo, v.up);
        let dist = (limit - a).abs();
        if dist > TOL && (v.lo == v.up || dist > 1e-9 * limit.abs().max(a.abs())) {
            return PrimalVerdict::Violated {
                row: None,
                detail: format!("column {} violates its bounds by {dist:.3e}", v.name),
            };
        }
    }
    for (i, r) in p.rows.iter().enumerate() {
        if r.sense == "n" {
            continue;
        }
        let Some(written) = written_range(p, r, x) else {
            return PrimalVerdict::Indeterminate {
                row: Some(i),
                detail: format!("row {} cannot be enclosed in directed arithmetic", r.name),
            };
        };
        let mut limits = match r
            .with_all_slopes(x, |_| {})
            .and_then(|at| RowLimits::new(p, r, &at, x, TOL))
        {
            Some(l) => l,
            None => RowLimits {
                low: if r.sense == "l" {
                    f64::NEG_INFINITY
                } else {
                    -TOL
                },
                high: if r.sense == "g" { f64::INFINITY } else { TOL },
                peak: r.rhs.abs(),
            },
        };
        // At a stationary point or higher-order zero of an unscaled nonlinear row (e.g.,
        // cos'(pi) = 0 or ((o-2)^4)' ~ 0), the pointwise gradient norm collapses even though
        // the row itself is O(1). Measure the row's own scale via |rhs| and a local slope
        // probe (linearly homogeneous under row scaling, so scaled violations like
        // 2^-24*(sqr(x)-4)=0 at x=1 remain strictly Violated).
        if r.affine.is_none()
            && limits.violated(written)
            && guaranteed_miss(r.sense, written) <= TOL
        {
            let mut row_scale_eff = r.rhs.abs();
            let mut active_cols = Vec::new();
            let _ = r.with_all_slopes(x, |j| active_cols.push(j));
            if !active_cols.is_empty() {
                let mut probe = x.to_vec();
                for &j in &active_cols {
                    let v = &p.cols[j];
                    if v.lo == v.up {
                        continue;
                    }
                    let step = 0.1 * x[j].abs().max(1.0);
                    let up = (x[j] + step).min(v.up);
                    let dn = (x[j] - step).max(v.lo);
                    probe[j] = if (up - x[j]).abs() >= (x[j] - dn).abs() {
                        up
                    } else {
                        dn
                    };
                }
                if let Some(at_p) = r.with_all_slopes(&probe, |_| {}) {
                    for (&j, &g) in at_p.gradient.iter() {
                        if p.cols.get(j).is_some_and(|v| v.lo != v.up) && g.is_finite() {
                            row_scale_eff = row_scale_eff.max(g.abs());
                        }
                    }
                }
            }
            let extra = (TOL * row_scale_eff).min(TOL);
            if r.sense != "l" {
                limits.low = limits.low.min(-extra);
            }
            if r.sense != "g" {
                limits.high = limits.high.max(extra);
            }
        }
        if limits.violated(written) {
            return PrimalVerdict::Violated {
                row: Some(i),
                detail: format!(
                    "row {} violates feasibility (enclosure [{:.3e}, {:.3e}])",
                    r.name, written[0], written[1]
                ),
            };
        }
        let miss = guaranteed_miss(r.sense, written);
        if miss > TOL {
            let eff_peak = if let Some(aff) = &r.affine {
                aff.terms.iter().fold(r.rhs.abs(), |acc, (&j, &g)| {
                    let v = &p.cols[j];
                    let drifted = v.lo != v.up
                        && v.initial != 0.
                        && x[j].abs() > 1e6_f64.max(100. * v.initial.abs());
                    if drifted {
                        acc
                    } else {
                        acc.max((g * x[j]).abs())
                    }
                })
            } else {
                limits.peak
            };
            let ulp_guard = TOL.max(24. * f64::EPSILON * eff_peak.min(limits.peak));
            if miss > ulp_guard {
                return PrimalVerdict::Violated {
                    row: Some(i),
                    detail: format!(
                        "row {} residual {miss:.3e} exceeds rounding bound {ulp_guard:.3e}",
                        r.name
                    ),
                };
            }
        }
        if !limits.holds(written) {
            return PrimalVerdict::Indeterminate {
                row: Some(i),
                detail: format!(
                    "row {} enclosure [{:.3e}, {:.3e}] straddles feasibility limit",
                    r.name, written[0], written[1]
                ),
            };
        }
    }
    PrimalVerdict::VerifiedFeasible
}

/// Three-way primal feasibility verification using 448-bit directed MPFR enclosures.
#[cfg(test)]
fn check_primal(p: &Problem, x: &[f64]) -> PrimalVerdict {
    check_primal_within(p, x, true)
}

/// Without `rounding`, a row may miss by all its own limits allow, as before the
/// bound on float rounding. Then `feasible_beside` has to say that a point is near.
fn check_primal_within(p: &Problem, x: &[f64], rounding: bool) -> PrimalVerdict {
    if x.len() != p.cols.len() || x.iter().any(|v| !v.is_finite()) {
        return PrimalVerdict::Violated {
            row: None,
            detail: "candidate primal vector is missing or non-finite".into(),
        };
    }
    let mut projected = Cow::Borrowed(x);
    for (j, (&a, v)) in x.iter().zip(&p.cols).enumerate() {
        if v.lo > v.up {
            return PrimalVerdict::Violated {
                row: None,
                detail: format!("conflicting bounds on {}", v.name),
            };
        }
        let limit = a.clamp(v.lo, v.up);
        let dist = (limit - a).abs();
        if dist > TOL {
            if v.lo == v.up || dist > 1e-9 * limit.abs().max(a.abs()) {
                return PrimalVerdict::Violated {
                    row: None,
                    detail: format!("column {} violates its bounds by {dist:.3e}", v.name),
                };
            }
            projected.to_mut()[j] = limit;
        }
    }
    let first = check_rows_primal(p, x, rounding);
    if !matches!(first, PrimalVerdict::VerifiedFeasible) {
        return first;
    }
    if let Cow::Owned(on_bound) = projected {
        return check_rows_primal(p, &on_bound, rounding);
    }
    PrimalVerdict::VerifiedFeasible
}

fn guaranteed_miss(sense: &str, [lo, hi]: [f64; 2]) -> f64 {
    match sense {
        "l" => lo.max(0.),
        "g" => (-hi).max(0.),
        "e" => lo.max(-hi).max(0.),
        _ => 0.,
    }
}

fn check_range_limits(
    i: usize,
    name: &str,
    tag: &str,
    limits: &RowLimits,
    range: [f64; 2],
) -> Option<PrimalVerdict> {
    if limits.violated(range) {
        Some(PrimalVerdict::Violated {
            row: Some(i),
            detail: format!(
                "{tag} row {name} violates feasibility ([{:.3e}, {:.3e}])",
                range[0], range[1]
            ),
        })
    } else if !limits.holds(range) {
        Some(PrimalVerdict::Indeterminate {
            row: Some(i),
            detail: format!("{tag} row {name} enclosure straddles feasibility limit"),
        })
    } else {
        None
    }
}

/// The exact values of a row at the sum `y + d`, which needs more digits than a float.
fn range_at(p: &Problem, r: &Row, y: &[f64], d: &[f64]) -> Option<[f64; 2]> {
    enclosure::original(&steps_at(p, r, d)?, y)
}

/// A row as written, with `d` added to the columns.
fn steps_at(p: &Problem, r: &Row, d: &[f64]) -> Option<Vec<Step>> {
    let mut steps = Vec::with_capacity(r.expression.len());
    for &step in &r.expression {
        match step {
            Step::Column(j) if d[j] != 0. => {
                steps.extend([step, Step::Number(d[j]), Step::Binary(Op::Add)]);
            }
            Step::Absent(_) if !p.omitted.is_empty() => return None,
            _ => steps.push(step),
        }
    }
    Some(steps)
}

/// For each free column that only one row has, the number of that row among those that
/// bind. Such a column follows its row: it is the objective, or a value to report.
fn only_rows(p: &Problem) -> Vec<Option<usize>> {
    let (mut only, mut seen) = (vec![None; p.cols.len()], vec![false; p.cols.len()]);
    for (ci, r) in p.rows.iter().filter(|r| r.sense != "n").enumerate() {
        for &step in &r.expression {
            if let Step::Column(j) = step
                && only[j] != Some(ci)
            {
                only[j] = (!seen[j]).then_some(ci);
                seen[j] = true;
            }
        }
    }
    for (row, v) in only.iter_mut().zip(&p.cols) {
        if v.lo != f64::NEG_INFINITY || v.up != f64::INFINITY {
            *row = None;
        }
    }
    only
}

/// Whether a point that holds all rows lies beside `x`: one move of at most 1e-6 and
/// 1e-9 of the level in every column, the objective and reported values included.
///
/// A row that misses by 1e-12 of a sum of squares of 1e6 shows nothing by itself. The
/// solver may have stopped there, or the rows contradict each other by that much
/// (`0.001*(u - v - x) <= 0` and `u - v - x >= 2e-6` at 1e8). Only a point that holds
/// them all together tells the two apart. Newton steps lead there, and the point they
/// reach is checked for itself, however it was found. It is a sum of two floats, as the
/// spacing of the floats is 1e-4 at 1e12: too wide for the rows, and for the bounds.
/// A free column that only one row has, like the objective, follows that row by up to
/// 1e-6 from any level. Any row may miss by as much.
fn feasible_beside(p: &Problem, x: &[f64], late: &impl Fn(usize) -> bool) -> bool {
    let n = x.len();
    let rows: Vec<&Row> = p.rows.iter().filter(|r| r.sense != "n").collect();
    let only = only_rows(p);
    let cap = |j: usize| {
        if only[j].is_some() {
            TOL
        } else {
            TOL.min(1e-9 * x[j].abs())
        }
    };
    // What a column may move, and then no more once a bound holds it.
    let mut room: Vec<f64> = (0..n)
        .map(|j| {
            if p.cols[j].lo == p.cols[j].up {
                0.
            } else {
                cap(j)
            }
        })
        .collect();
    // The point is y + d, always within the bounds.
    let (mut y, mut d) = (x.to_vec(), vec![0.; n]);
    for (yj, v) in y.iter_mut().zip(&p.cols) {
        *yj = yj.clamp(v.lo, v.up);
    }
    // Rows the step has to close. An inequality joins once it is broken.
    let mut closing: Vec<bool> = rows.iter().map(|r| r.sense == "e").collect();
    let (mut least, mut patience) = (f64::INFINITY, 2);
    for _ in 0..24 {
        // `y - x` is exact, as the two are close.
        if late(0) || (0..n).any(|j| ((y[j] - x[j]) + d[j]).abs() > cap(j)) {
            return false;
        }
        let mut at = Vec::with_capacity(rows.len());
        let (mut most, mut joined) = (0.0f64, false);
        for (r, closing) in rows.iter().zip(&mut closing) {
            let (Some([lo, hi]), Some(slopes)) =
                (range_at(p, r, &y, &d), r.with_all_slopes(&y, |_| {}))
            else {
                return false;
            };
            // Only what can move limits how closely the step can meet the row.
            let peak = slopes
                .gradient
                .iter()
                .filter(|(j, _)| p.cols[**j].lo != p.cols[**j].up)
                .fold(0.0f64, |a, (&j, &g)| a.max((g * y[j]).abs()));
            let over = match r.sense {
                "l" => hi,
                "g" => -lo,
                _ => hi.max(-lo),
            };
            if !over.is_finite() || !peak.is_finite() {
                return false;
            }
            // What a sum of two floats leaves, and below what any row may miss.
            let enough = (64. * f64::EPSILON * f64::EPSILON * peak).min(1e-3 * TOL);
            if over > enough {
                most = most.max(over / enough);
                joined |= !*closing;
                *closing = true;
            }
            at.push((lo + 0.5 * (hi - lo), slopes.gradient));
        }
        if most == 0. {
            return true;
        }
        // Rows that contradict each other keep a miss that no step makes smaller.
        if joined || most < 0.5 * least {
            (least, patience) = (most, 2);
        } else if patience > 0 {
            patience -= 1;
        } else {
            return false;
        }
        let mut entries: Vec<(usize, usize, f64)> = (0..n).map(|j| (j, j, 1.)).collect();
        let mut target = vec![0.; n];
        for (value, gradient) in closing
            .iter()
            .zip(&at)
            .filter_map(|(&c, row)| c.then_some(row))
        {
            let unit = gradient
                .iter()
                .fold(0.0f64, |a, (&j, &g)| a.max((g * room[j]).abs()));
            if unit == 0. {
                continue;
            }
            let i = target.len();
            entries.extend(
                gradient
                    .iter()
                    .map(|(&j, &g)| (i, j, g * room[j] / unit))
                    .filter(|e| e.2 != 0.),
            );
            entries.push((i, i, -LSQ_REG));
            target.push(-value / unit);
        }
        let Some(f) = inertia::factor(target.len(), entries.iter().copied(), late) else {
            return false;
        };
        let mut step = f.solve(target.clone());
        // Once more for what the regularization and rounding left.
        let mut rest = target;
        for &(i, j, a) in &entries {
            if i < n {
                rest[i] -= step[i];
            } else if i != j {
                rest[i] -= a * step[j];
                rest[j] -= a * step[i];
            }
        }
        for (s, c) in step.iter_mut().zip(f.solve(rest)) {
            *s += c;
        }
        let mut blocked = false;
        for j in 0..n {
            step[j] *= room[j];
            if !step[j].is_finite() {
                return false;
            }
            let v = &p.cols[j];
            if d[j] == 0. && (y[j] == v.lo && step[j] < 0. || y[j] == v.up && step[j] > 0.) {
                // Held by its bound: the others have to do it.
                room[j] = 0.;
                blocked = true;
            }
        }
        if blocked {
            (least, patience) = (f64::INFINITY, 2);
            continue;
        }
        for (j, v) in p.cols.iter().enumerate() {
            let by = d[j] + step[j];
            // Near a bound the distance to it is exact.
            (y[j], d[j]) = if by > v.up - y[j] {
                (v.up, 0.)
            } else if by < v.lo - y[j] {
                (v.lo, 0.)
            } else {
                let near = y[j] + by;
                (near, (y[j] - near) + by)
            };
        }
    }
    false
}

fn check_rows_primal(p: &Problem, x: &[f64], rounding: bool) -> PrimalVerdict {
    let default_limits = |r: &Row| RowLimits {
        low: if r.sense == "l" {
            f64::NEG_INFINITY
        } else {
            -TOL
        },
        high: if r.sense == "g" { f64::INFINITY } else { TOL },
        peak: r.rhs.abs(),
    };
    for (i, r) in p.rows.iter().enumerate() {
        if r.sense == "n" {
            if (written_range(p, r, x).is_none() && !defined_affine(&r.expression))
                || (r.affine.is_none() && enclosure::original(&r.folded, x).is_none())
            {
                return PrimalVerdict::Indeterminate {
                    row: Some(i),
                    detail: format!("free row {} cannot be enclosed", r.name),
                };
            }
            continue;
        }
        let Some(written) = written_range(p, r, x) else {
            return PrimalVerdict::Indeterminate {
                row: Some(i),
                detail: format!("row {} cannot be enclosed in directed arithmetic", r.name),
            };
        };
        let limits = match r.with_all_slopes(x, |_| {}) {
            Some(at) => match RowLimits::new(p, r, &at, x, TOL) {
                Some(l) => l,
                None => {
                    return PrimalVerdict::Indeterminate {
                        row: Some(i),
                        detail: format!("row {} limits are non-finite", r.name),
                    };
                }
            },
            None => default_limits(r),
        };
        if limits.violated(written) {
            return PrimalVerdict::Violated {
                row: Some(i),
                detail: format!(
                    "row {} violates feasibility (enclosure [{:.3e}, {:.3e}])",
                    r.name, written[0], written[1]
                ),
            };
        }
        // Cancellation / ULP guard: guaranteed residuals above TOL must be
        // explainable by binary64 rounding of non-drifted row terms.
        let miss = guaranteed_miss(r.sense, written);
        if rounding && miss > TOL {
            let eff_peak = if let Some(aff) = &r.affine {
                aff.terms.iter().fold(r.rhs.abs(), |acc, (&j, &g)| {
                    let v = &p.cols[j];
                    let drifted = v.lo != v.up
                        && v.initial != 0.
                        && x[j].abs() > 1e6_f64.max(100. * v.initial.abs());
                    if drifted {
                        acc
                    } else {
                        acc.max((g * x[j]).abs())
                    }
                })
            } else {
                limits.peak
            };
            let ulp_guard = TOL.max(24. * f64::EPSILON * eff_peak.min(limits.peak));
            if miss > ulp_guard {
                return PrimalVerdict::Violated {
                    row: Some(i),
                    detail: format!(
                        "row {} residual {miss:.3e} exceeds rounding bound {ulp_guard:.3e}",
                        r.name
                    ),
                };
            }
        }
        if !limits.holds(written) {
            return PrimalVerdict::Indeterminate {
                row: Some(i),
                detail: format!(
                    "row {} enclosure [{:.3e}, {:.3e}] straddles feasibility limit",
                    r.name, written[0], written[1]
                ),
            };
        }
        let Some(upeak) = uncertainty::peak(r, x) else {
            return PrimalVerdict::Indeterminate {
                row: Some(i),
                detail: format!("row {} interior peak cannot be bounded", r.name),
            };
        };
        if 1e-13 * limits.peak.max(upeak) > TOL {
            let Some(tested) = uncertainty::interval(r, x) else {
                return PrimalVerdict::Indeterminate {
                    row: Some(i),
                    detail: format!("row {} library-uncertainty interval is undefined", r.name),
                };
            };
            if let Some(v) = check_range_limits(i, &r.name, "uncertainty", &limits, tested) {
                return v;
            }
        }
        if r.affine.is_none() {
            let Some(tree) = enclosure::original(&r.folded, x) else {
                return PrimalVerdict::Indeterminate {
                    row: Some(i),
                    detail: format!("folded row {} cannot be enclosed", r.name),
                };
            };
            if let Some(v) = check_range_limits(i, &r.name, "folded", &limits, tree) {
                return v;
            }
        }
    }
    PrimalVerdict::VerifiedFeasible
}

struct Ctx<'a> {
    p: &'a Problem,
    sign: f64,
    x: &'a [f64],
    constrained: Vec<(usize, &'a Row)>,
    values: Vec<f64>,
    jac_pat: Vec<[i32; 2]>,
    jac: Vec<f64>,
    hess_pat: Vec<[i32; 2]>,
    row_peak: Vec<f64>,
    row_norm: Vec<f64>,
    phys_scale: Vec<f64>,
    row_scale: Vec<f64>,
    rhs_scale: Vec<f64>,
    fixed: Vec<bool>,
    own_obj: Option<(usize, f64)>,
    again: bool,
}

struct RecoveredDuals {
    lambda: Vec<f64>,
    z_lo: Vec<f64>,
    z_up: Vec<f64>,
}

struct MultiplierFit {
    row_lam: Vec<f64>,
    rhs_scale: f64,
    /// What the multipliers leave of the gradient, and the size of its terms.
    col_grad: Vec<f64>,
    col_scale: Vec<f64>,
    /// Column units of the fit.
    weight: Vec<f64>,
}

struct TangentSpace {
    columns: Vec<Option<usize>>,
    rows: Vec<Option<usize>>,
    norms: Vec<f64>,
    linear: Vec<bool>,
    weak: Vec<bool>,
    diagonal: Vec<f64>,
    free: usize,
    scale: Vec<f64>,
    curv_unit: f64,
    has_curv: bool,
}

/// Independent NLP local-optimality certification from `(p, s, x)` alone.
///
/// A convex problem refused here gets a second look for two things the first one
/// misses: multipliers the search let go of too early, and a row that misses by more
/// than float rounding although a feasible point lies beside. A feasible point with
/// prices of the right sign is a global optimum there. Whatever the second look confirms
/// was a refusal before, so it asks for a proof where the first look accepts a
/// tolerance, both for the feasible point and for the convexity. Any other problem, and
/// one that runs out of time, keeps the verdict of the first look.
pub(crate) fn certify(p: &Problem, s: &Solve, x: &[f64]) -> CertVerdict {
    let started = Instant::now();
    let late = |work: usize| work > FACTOR_WORK_LIMIT || out_of_time(p, started);
    let first = certify_inner(p, s, x, true, false, started);
    if matches!(
        first,
        CertVerdict::FeasibleNonoptimal(_) | CertVerdict::Infeasible(_)
    ) {
        let second = certify_inner(p, s, x, true, true, started);
        if matches!(second, CertVerdict::Certified(_)) && feasible_beside(p, x, &late) {
            return second;
        }
    }
    first
}

fn out_of_time(p: &Problem, started: Instant) -> bool {
    started.elapsed().as_secs_f64() > p.options.get("reslim").copied().unwrap_or(1000.)
}

fn certify_inner(
    p: &Problem,
    s: &Solve,
    x: &[f64],
    allow_kink_branches: bool,
    again: bool,
    started: Instant,
) -> CertVerdict {
    let budget_reason: Cell<Option<&'static str>> = Cell::new(None);
    let late = |work: usize| {
        if out_of_time(p, started) {
            budget_reason.set(Some("time limit"));
            true
        } else if work > FACTOR_WORK_LIMIT {
            budget_reason.set(Some("the matrix of the equations could not be factored"));
            true
        } else {
            false
        }
    };

    match check_primal_within(p, x, !again) {
        PrimalVerdict::VerifiedFeasible => {}
        PrimalVerdict::Violated { detail, .. } => {
            return CertVerdict::Infeasible(RejectReason::PrimalViolated(detail));
        }
        PrimalVerdict::Indeterminate { detail, .. } => {
            return CertVerdict::Indeterminate(RejectReason::PrimalIndeterminate(detail));
        }
    }
    let n = p.cols.len();
    let fixed: Vec<bool> = p.cols.iter().map(|v| v.lo == v.up).collect();
    let not_convex = || {
        let why = "no proof that the problem is convex";
        CertVerdict::FeasibleNonoptimal(RejectReason::CurvatureOrDescent(why.into()))
    };
    if n == 0 || fixed.iter().all(|&f| f) || constant_objective(p).is_some() {
        if again && !proven_convex(p, &vec![0.; p.rows.len()], &late) {
            return not_convex();
        }
        return CertVerdict::Certified(Certified(()));
    }

    let constrained: Vec<(usize, &Row)> = p
        .rows
        .iter()
        .enumerate()
        .filter(|(_, r)| r.sense != "n")
        .collect();
    let m = constrained.len();
    let Ok(mut graph) = compile(n, constrained.iter().map(|(_, r)| *r), s.line) else {
        return CertVerdict::Indeterminate(RejectReason::InvalidCandidate(
            "cannot compile nonlinear verification graph".into(),
        ));
    };
    let mut values = vec![0.; m];
    if !graph.constraints(x, &mut values) || values.iter().any(|v| !v.is_finite()) {
        return CertVerdict::Indeterminate(RejectReason::InvalidCandidate(
            "non-finite constraint evaluation in verifier".into(),
        ));
    }
    let jac_pat = graph.jacobian_pattern().to_vec();
    let hess_pat = graph.hessian_pattern().to_vec();
    let mut jac = vec![0.; jac_pat.len()];
    if !graph.jacobian(x, &mut jac) || jac.iter().any(|g| !g.is_finite()) {
        return CertVerdict::Indeterminate(RejectReason::InvalidCandidate(
            "undefined Jacobian at candidate".into(),
        ));
    }
    let mut row_peak: Vec<f64> = constrained.iter().map(|(_, r)| r.rhs.abs()).collect();
    let mut row_norm = vec![0f64; m];
    for (&[i, j], &g) in jac_pat.iter().zip(&jac) {
        let (ci, j) = (i as usize, j as usize);
        row_peak[ci] = row_peak[ci].max((g * x[j]).abs());
        if !fixed[j] {
            row_norm[ci] = row_norm[ci].max(g.abs());
        }
    }
    let own_obj = explicit_objective_row(p, &constrained);
    let (phys_scale, row_scale, rhs_scale) =
        physical_scales(p, x, &constrained, &jac_pat, &jac, &row_peak, &fixed);
    let ctx = Ctx {
        p,
        sign: if s.maximize { -1. } else { 1. },
        x,
        constrained,
        values,
        jac_pat,
        jac,
        hess_pat,
        row_peak,
        row_norm,
        phys_scale,
        row_scale,
        rhs_scale,
        fixed,
        own_obj,
        again,
    };

    let mut dual = match ctx.recover_multipliers(&late) {
        Ok(rec) => rec,
        Err(reason) => {
            if let Some(why) = budget_reason.get() {
                return CertVerdict::BudgetUnfinished(why);
            }
            return CertVerdict::FeasibleNonoptimal(reason);
        }
    };
    if again {
        ctx.clear_idle_prices(&mut dual.lambda);
        if !proven_convex(p, &dual.lambda, &late) {
            return not_convex();
        }
    }
    let is_convex = again || is_proven_convex(p, &mut graph, x, &dual.lambda);
    if let Some((kink_ci, msg)) = ctx.check_kinks(&dual.lambda, is_convex) {
        // If the kink sits strictly in the objective row at a tie point a(x) == b(x),
        // certify iff EVERY active smooth branch independently passes certification,
        // propagating BudgetUnfinished when no branch conclusively fails.
        if allow_kink_branches
            && ctx.is_obj_row(kink_ci)
            && !ctx.has_other_kinks(&dual.lambda, kink_ci)
            && let Some(branches) = ctx.objective_kink_branches(ctx.constrained[kink_ci].0)
        {
            let mut unfinished: Option<&'static str> = None;
            let mut failed = false;
            for b in &branches {
                match certify_inner(b, s, x, false, false, started) {
                    CertVerdict::Certified(_) => {}
                    CertVerdict::BudgetUnfinished(why) => {
                        unfinished.get_or_insert(why);
                    }
                    _ => {
                        failed = true;
                        break;
                    }
                }
            }
            if !failed {
                return match unfinished {
                    Some(why) => CertVerdict::BudgetUnfinished(why),
                    None => CertVerdict::Certified(Certified(())),
                };
            }
        }
        return CertVerdict::FeasibleNonoptimal(RejectReason::KinkInEnclosure(msg));
    }
    let h_at_x = ctx.hessian_at(&mut graph, x, &dual.lambda);
    let mut grad = vec![0.; n];
    let mut denom = vec![0.; n];
    if let Some(reason) = ctx.check_dual_and_complementarity(
        &dual,
        h_at_x.as_deref(),
        graph.quadratic(),
        &mut grad,
        &mut denom,
    ) {
        return CertVerdict::FeasibleNonoptimal(reason);
    }

    // Binary64 roundoff of grad(x): 32 * eps * (sum_k |H_{jk} * x_k| + additive leaf slope cancellation).
    // Kept separate from the unaugmented dual denominator D_j.
    let mut grad_ulp = vec![0.0f64; n];
    if let Some(h_ulp) = h_at_x.as_deref() {
        for (&[i, j], &v) in ctx.hess_pat.iter().zip(h_ulp) {
            let (a, b) = (i as usize, j as usize);
            grad_ulp[a] += (v * x[b]).abs();
            if a != b {
                grad_ulp[b] += (v * x[a]).abs();
            }
        }
    }
    for (ci, &(_, r)) in ctx.constrained.iter().enumerate() {
        if dual.lambda[ci] != 0. && r.affine.is_none() {
            add_additive_term_slopes(r, x, dual.lambda[ci].abs(), &mut grad_ulp);
        }
    }
    grad_ulp.iter_mut().for_each(|u| *u *= 64. * f64::EPSILON);

    let mut unsettled = Vec::new();
    let mut inward_bound = vec![false; n];
    for j in 0..n {
        if ctx.fixed[j] {
            continue;
        }
        let (r, d) = (grad[j], denom[j]);
        if r.abs() > DUAL_REL_TOL * d && r.abs() > grad_ulp[j] && r != 0. {
            unsettled.push(j);
            let v = &p.cols[j];
            if v.lo.is_finite()
                && (x[j] - v.lo) <= 1e-6 * v.lo.abs().max(ctx.row_scale[j])
                && r < 0.
            {
                inward_bound[j] = true;
            }
            if v.up.is_finite()
                && (v.up - x[j]) <= 1e-6 * v.up.abs().max(ctx.row_scale[j])
                && r > 0.
            {
                inward_bound[j] = true;
            }
        }
    }

    let has_underflow = ctx.check_underflow(&dual.lambda);
    if !again && !has_underflow && ctx.equations_determine(&late) {
        return CertVerdict::Certified(Certified(()));
    }
    if let Some(why) = budget_reason.get() {
        return CertVerdict::BudgetUnfinished(why);
    }
    match ctx.check_curvature_and_step(
        &mut graph,
        &dual,
        &grad,
        &denom,
        &grad_ulp,
        &unsettled,
        &inward_bound,
        is_convex,
        has_underflow,
        &late,
        &budget_reason,
    ) {
        Ok(None) if !is_convex && ctx.falls_beside(&mut graph, &dual, &denom, &late).is_some() => {
            CertVerdict::FeasibleNonoptimal(RejectReason::CurvatureOrDescent(
                "a better point lies beside".into(),
            ))
        }
        Ok(None) => CertVerdict::Certified(Certified(())),
        Ok(Some(why)) => CertVerdict::BudgetUnfinished(why),
        Err(reason) => {
            if let Some(why) = budget_reason.get() {
                return CertVerdict::BudgetUnfinished(why);
            }
            CertVerdict::FeasibleNonoptimal(reason)
        }
    }
}

/// Physical variable scales from `|x_j|` and affine row terms only (never loose bounds or fixed 1.0).
fn physical_scales(
    p: &Problem,
    x: &[f64],
    constrained: &[(usize, &Row)],
    jac_pat: &[[i32; 2]],
    jac: &[f64],
    row_peak: &[f64],
    fixed: &[bool],
) -> (Vec<f64>, Vec<f64>, Vec<f64>) {
    let n = p.cols.len();
    let (mut rhs_imp, mut hom_imp, mut any_imp) = (
        vec![0.0f64; n],
        vec![f64::INFINITY; n],
        vec![f64::INFINITY; n],
    );
    for (&[i, j], &g) in jac_pat.iter().zip(jac) {
        let (ci, j) = (i as usize, j as usize);
        if fixed[j] || g == 0. || row_peak[ci] == 0. {
            continue;
        }
        let s = row_peak[ci] / g.abs();
        if !(s.is_finite() && s > 0.) {
            continue;
        }
        any_imp[j] = any_imp[j].min(s);
        let r = constrained[ci].1;
        if r.sense == "e" {
            if r.affine.is_some() {
                if r.rhs != 0. {
                    let rs = r.rhs.abs() / g.abs();
                    if rs.is_finite() && rs > 0. {
                        rhs_imp[j] = rhs_imp[j].max(rs);
                    }
                } else {
                    hom_imp[j] = hom_imp[j].min(s);
                }
            } else if crate::auglag::objective::linear_term(&r.folded, j).is_some() {
                hom_imp[j] = hom_imp[j].min(s);
            }
        }
    }
    for _ in 0..2 {
        let mut next = rhs_imp.clone();
        for &(_, r) in constrained {
            let Some(aff) = r.affine.as_ref().filter(|_| r.sense == "e") else {
                continue;
            };
            let peak = aff.terms.iter().fold(r.rhs.abs(), |acc, (&j, &g)| {
                if !fixed[j] && rhs_imp[j] > 0. {
                    acc.max((g * rhs_imp[j]).abs())
                } else {
                    acc
                }
            });
            if peak > 0. {
                for (&j, &g) in &aff.terms {
                    if !fixed[j] && g != 0. {
                        let s = peak / g.abs();
                        if s.is_finite() && s > 0. {
                            next[j] = next[j].max(s);
                        }
                    }
                }
            }
        }
        rhs_imp = next;
    }
    let (mut phys, mut row_s) = (vec![0.; n], vec![0.; n]);
    for j in 0..n {
        let ax = x[j].abs();
        let aff = if rhs_imp[j] > 0. {
            rhs_imp[j]
        } else if hom_imp[j].is_finite() {
            hom_imp[j]
        } else {
            0.
        };
        let any = if any_imp[j].is_finite() {
            any_imp[j]
        } else {
            0.
        };
        row_s[j] = if ax > 0. { ax.max(aff) } else { aff.max(any) };
        phys[j] = if ax > 0. { ax } else { aff.max(any) };
    }
    (phys, row_s, rhs_imp)
}

fn explicit_objective_row(p: &Problem, constrained: &[(usize, &Row)]) -> Option<(usize, f64)> {
    let v = p.cols.first()?;
    if v.lo.is_finite() || v.up.is_finite() {
        return None;
    }
    let mut uses = constrained
        .iter()
        .enumerate()
        .filter(|(_, (_, r))| match &r.affine {
            Some(a) => a.terms.contains_key(&0),
            None => r.folded.contains(&Step::Column(0)),
        });
    let (ci, (_, r)) = uses.next()?;
    if r.sense != "e" || uses.next().is_some() {
        return None;
    }
    let coef = match &r.affine {
        Some(a) => *a.terms.get(&0)?,
        None => crate::auglag::objective::linear_term(&r.folded, 0)?,
    };
    (coef.is_finite() && coef.abs() > 1e-12).then_some((ci, coef))
}

impl<'a> Ctx<'a> {
    fn is_elim(&self, j: usize) -> bool {
        self.fixed[j] || (self.own_obj.is_some() && j == 0)
    }

    fn is_obj_row(&self, ci: usize) -> bool {
        self.own_obj.is_some_and(|(o, _)| o == ci)
    }

    /// A free column needs two priced rows, or none: nothing else can balance a single
    /// price. So that price is zero, and what the fit gives it is rounding, of any sign.
    /// That holds for a value that is only reported, and for one whose limit is slack.
    /// The later checks do without these prices. They take the slope of the objective
    /// itself for granted, so its rows keep theirs.
    fn clear_idle_prices(&self, lambda: &mut [f64]) {
        let free = |j: usize| {
            let v = &self.p.cols[j];
            j != 0 && v.lo == f64::NEG_INFINITY && v.up == f64::INFINITY
        };
        let mut objective = vec![false; lambda.len()];
        for &[i, j] in &self.jac_pat {
            objective[i as usize] |= j == 0;
        }
        for _ in 0..32 {
            let (mut count, mut row) = (vec![0; self.p.cols.len()], vec![0; self.p.cols.len()]);
            for &[i, j] in &self.jac_pat {
                if lambda[i as usize] != 0. {
                    count[j as usize] += 1;
                    row[j as usize] = i as usize;
                }
            }
            let mut idle = false;
            for j in (0..count.len()).filter(|&j| count[j] == 1 && free(j)) {
                if !objective[row[j]] && lambda[row[j]] != 0. {
                    lambda[row[j]] = 0.;
                    idle = true;
                }
            }
            if !idle {
                break;
            }
        }
    }

    fn recover_multipliers(
        &self,
        late: &impl Fn(usize) -> bool,
    ) -> Result<RecoveredDuals, RejectReason> {
        let (n, m) = (self.p.cols.len(), self.constrained.len());
        let mut lambda = vec![0.; m];
        let mut f_eff = vec![0.; n];
        if let Some((ci, coef)) = self.own_obj {
            lambda[ci] = -self.sign / coef;
            for (&[i, j], &g) in self.jac_pat.iter().zip(&self.jac) {
                if i as usize == ci && j != 0 {
                    f_eff[j as usize] += lambda[ci] * g;
                }
            }
        } else {
            f_eff[0] = self.sign;
        }

        let mut row_entries: Vec<Vec<(usize, f64)>> = vec![Vec::new(); m];
        for (&[i, j], &g) in self.jac_pat.iter().zip(&self.jac) {
            let (ci, j) = (i as usize, j as usize);
            if !self.is_obj_row(ci) && g != 0. && !self.is_elim(j) {
                row_entries[ci].push((j, g));
            }
        }
        let mut cand_rows = Vec::new();
        for (ci, &(_, r)) in self.constrained.iter().enumerate() {
            if self.is_obj_row(ci) || row_entries[ci].is_empty() {
                continue;
            }
            if r.sense == "e" {
                cand_rows.push((ci, true, 0.0f64));
            } else {
                let slack = if r.sense == "l" {
                    -self.values[ci]
                } else {
                    self.values[ci]
                }
                .max(0.);
                if slack <= 1e-4 * self.row_peak[ci].max(self.row_norm[ci]).max(TOL) {
                    cand_rows.push((ci, false, if r.sense == "l" { 1. } else { -1. }));
                }
            }
        }

        let mut row_imp = vec![f64::INFINITY; n];
        for (ci, entries) in row_entries.iter().enumerate() {
            if self.row_peak[ci] > 0. {
                for &(j, g) in entries {
                    let s = self.row_peak[ci] / g.abs();
                    if s.is_finite() && s > 0. {
                        row_imp[j] = row_imp[j].min(s);
                    }
                }
            }
        }
        let mut active_bound = vec![0i8; n];
        for j in 0..n {
            if self.is_elim(j) {
                continue;
            }
            let v = &self.p.cols[j];
            let rimp = if row_imp[j].is_finite() {
                row_imp[j].min(1.0)
            } else {
                0.0
            };
            let btol = |bound: f64| {
                let mut bref = bound.abs().max(self.rhs_scale[j]).max(rimp);
                if bref == 0. && v.lo.is_finite() && v.up.is_finite() {
                    let span = v.up - v.lo;
                    if span > 0. && span.is_finite() {
                        bref = span.min(1.0);
                    }
                }
                (1e-5 * bref.min(1.0))
                    .max(1e-7 * bref)
                    .max(64. * f64::EPSILON * bound.abs())
            };
            let lo_act = v.lo.is_finite() && (self.x[j] - v.lo) <= btol(v.lo);
            let up_act = v.up.is_finite() && (v.up - self.x[j]) <= btol(v.up);
            active_bound[j] = match (lo_act, up_act) {
                (true, false) => -1,
                (false, true) => 1,
                (true, true) => {
                    if (self.x[j] - v.lo).abs() <= (v.up - self.x[j]).abs() {
                        -1
                    } else {
                        1
                    }
                }
                (false, false) => 0,
            };
        }

        let touching = active_bound.clone();
        let mut active_rows = vec![true; cand_rows.len()];
        let mut row_lam = vec![0.; cand_rows.len()];
        let (mut z_lo, mut z_up) = (vec![0.; n], vec![0.; n]);
        let mut seen: Vec<(Vec<bool>, Vec<i8>)> = Vec::new();

        for _ in 0..32 {
            let MultiplierFit {
                row_lam: fitted,
                rhs_scale,
                col_grad,
                col_scale,
                ..
            } = self.fit_multipliers(
                &f_eff,
                &row_entries,
                &cand_rows,
                &active_rows,
                &active_bound,
                late,
            )?;
            row_lam = fitted;
            z_lo.fill(0.);
            z_up.fill(0.);
            let mut worst_ineq: Option<(f64, usize)> = None;
            for (k, &(ci, is_eq, want_sign)) in cand_rows.iter().enumerate() {
                if !active_rows[k] || is_eq {
                    continue;
                }
                let wrong = -want_sign * row_lam[k];
                let tol = 1e-11 * (rhs_scale / self.row_norm[ci].max(1e-300));
                if wrong > tol && worst_ineq.is_none_or(|(w, _)| wrong > w) {
                    worst_ineq = Some((wrong, k));
                }
            }
            let mut wrong_bounds = Vec::new();
            for j in 0..n {
                if active_bound[j] == 0 {
                    continue;
                }
                let z = if active_bound[j] == -1 {
                    col_grad[j]
                } else {
                    -col_grad[j]
                };
                if z < -1e-11 * col_scale[j] {
                    let w_j = if self.phys_scale[j] > 0. {
                        self.phys_scale[j]
                    } else {
                        1.
                    };
                    wrong_bounds.push((j, -z * w_j));
                } else if active_bound[j] == -1 {
                    z_lo[j] = z.max(0.);
                } else {
                    z_up[j] = z.max(0.);
                }
            }
            if worst_ineq.is_none() && wrong_bounds.is_empty() {
                for (k, &(_, is_eq, want_sign)) in cand_rows.iter().enumerate() {
                    if !is_eq && want_sign * row_lam[k] < 0. {
                        row_lam[k] = 0.;
                    }
                }
                break;
            }
            seen.push((active_rows.clone(), active_bound.clone()));
            if !wrong_bounds.is_empty() {
                if wrong_bounds.len() <= 4 {
                    let &(j, _) = wrong_bounds
                        .iter()
                        .max_by(|a, b| a.1.total_cmp(&b.1))
                        .unwrap();
                    active_bound[j] = 0;
                } else {
                    for (j, _) in wrong_bounds {
                        active_bound[j] = 0;
                    }
                }
            } else if let Some((_, k)) = worst_ineq {
                active_rows[k] = false;
            }
            if seen
                .iter()
                .any(|(r, b)| *r == active_rows && *b == active_bound)
            {
                break;
            }
        }
        // Leftover gradient: see whether the search let go of a constraint it needs.
        let mut left = f_eff.clone();
        let mut size: Vec<f64> = f_eff.iter().map(|v| v.abs()).collect();
        for (&l, &(ci, is_eq, want_sign)) in row_lam.iter().zip(&cand_rows) {
            // The search may also have ended with a wrong sign, which does not count.
            if !is_eq && want_sign * l < 0. {
                continue;
            }
            for &(j, g) in &row_entries[ci] {
                left[j] += l * g;
                size[j] += (l * g).abs();
            }
        }
        let free = |j: usize| !self.is_elim(j) && z_lo[j] == 0. && z_up[j] == 0.;
        if self.again
            && (0..n).any(|j| free(j) && left[j].abs() > DUAL_REL_TOL * size[j])
            && let Some((fit, bounds)) = self.signed_multipliers(
                &f_eff,
                &row_entries,
                &cand_rows,
                &touching,
                active_rows,
                active_bound,
                late,
            )
        {
            row_lam = fit.row_lam;
            for j in 0..n {
                let z = (-f64::from(bounds[j]) * fit.col_grad[j]).max(0.);
                z_lo[j] = if bounds[j] == -1 { z } else { 0. };
                z_up[j] = if bounds[j] == 1 { z } else { 0. };
            }
        }
        for (k, &(ci, is_eq, want_sign)) in cand_rows.iter().enumerate() {
            let l = row_lam[k];
            lambda[ci] = if !is_eq && want_sign * l < 0. { 0. } else { l };
        }
        Ok(RecoveredDuals { lambda, z_lo, z_up })
    }

    /// Multipliers of the rows taken as active that leave the least gradient on the
    /// columns not held by a bound, without regard to their signs.
    fn fit_multipliers(
        &self,
        f_eff: &[f64],
        row_entries: &[Vec<(usize, f64)>],
        cand_rows: &[(usize, bool, f64)],
        active_rows: &[bool],
        active_bound: &[i8],
        late: &impl Fn(usize) -> bool,
    ) -> Result<MultiplierFit, RejectReason> {
        let n = self.p.cols.len();
        let mut col_pos = vec![None; n];
        let mut free_cols = Vec::new();
        for j in 0..n {
            if !self.is_elim(j) && active_bound[j] == 0 {
                col_pos[j] = Some(free_cols.len());
                free_cols.push(j);
            }
        }
        let n_free = free_cols.len();
        let mut seen_eq: HashSet<Vec<(usize, u64)>> = HashSet::new();
        let act_idx: Vec<usize> = (0..cand_rows.len())
            .filter(|&k| {
                if !active_rows[k] {
                    return false;
                }
                let (ci, is_eq, _) = cand_rows[k];
                let mut rmax = 0.0f64;
                let mut touched = false;
                for &(j, g) in &row_entries[ci] {
                    if col_pos[j].is_some() && g != 0. {
                        touched = true;
                        rmax = rmax.max(g.abs());
                    }
                }
                if !touched {
                    return false;
                }
                // Deduplicate identical normalized equality rows (e.g. repeated accounting rows)
                // so sparse LDL^T does not form a dense clique of identical equations.
                if is_eq && row_entries[ci].len() <= 16 && rmax > 0. {
                    let mut key: Vec<(usize, f64)> = row_entries[ci]
                        .iter()
                        .filter(|&&(j, g)| col_pos[j].is_some() && g != 0.)
                        .copied()
                        .collect();
                    key.sort_unstable_by_key(|&(j, _)| j);
                    let sign = if key[0].1 < 0. { -1. } else { 1. };
                    let norm_key: Vec<(usize, u64)> = key
                        .into_iter()
                        .map(|(j, g)| (j, (sign * g / rmax).to_bits()))
                        .collect();
                    if !seen_eq.insert(norm_key) {
                        return false;
                    }
                }
                true
            })
            .collect();
        let m_act = act_idx.len();
        let mut row_lam = vec![0.; cand_rows.len()];
        let mut weight = vec![1.0f64; n];
        let mut rhs_scale = 1.0f64;

        if m_act > 0 && n_free > 0 {
            let max_rs = free_cols
                .iter()
                .map(|&j| self.row_scale[j])
                .fold(0.0f64, f64::max);
            let mut jmax = vec![0.0f64; n_free];
            for &k in &act_idx {
                for &(j, g) in &row_entries[cand_rows[k].0] {
                    if let Some(pos) = col_pos[j] {
                        jmax[pos] = jmax[pos].max(g.abs());
                    }
                }
            }
            let col_s: Vec<f64> = free_cols
                .iter()
                .enumerate()
                .map(|(pos, &j)| {
                    let s = self.row_scale[j];
                    let c = if s > 0. && s.is_finite() && (max_rs == 0. || s >= 1e-24 * max_rs) {
                        s
                    } else if jmax[pos] > 0. && jmax[pos].is_finite() {
                        1.0 / jmax[pos]
                    } else if s > 0. && s.is_finite() {
                        s
                    } else {
                        1.0
                    };
                    c.log2().round().exp2()
                })
                .collect();
            for (&j, &c) in free_cols.iter().zip(&col_s) {
                weight[j] = c;
            }
            let row_s: Vec<f64> = act_idx
                .iter()
                .map(|&k| {
                    let rmax = row_entries[cand_rows[k].0]
                        .iter()
                        .filter_map(|&(j, g)| Some((g * col_s[col_pos[j]?]).abs()))
                        .fold(0.0f64, f64::max);
                    if rmax > 0. && rmax.is_finite() {
                        1.0 / rmax.log2().round().exp2()
                    } else {
                        1.0
                    }
                })
                .collect();
            let rnorm = free_cols
                .iter()
                .enumerate()
                .map(|(pos, &j)| (f_eff[j] * col_s[pos]).abs())
                .fold(0.0f64, f64::max);
            rhs_scale = if rnorm > 0. && rnorm.is_finite() {
                rnorm.log2().round().exp2()
            } else {
                1.0
            };

            let size = n_free + m_act;
            let mut entries = Vec::with_capacity(size + self.jac_pat.len());
            for j in 0..n_free {
                entries.push((j, j, 1.0));
            }
            for (r, &k) in act_idx.iter().enumerate() {
                entries.push((n_free + r, n_free + r, -LSQ_REG));
                for &(j, g) in &row_entries[cand_rows[k].0] {
                    if let Some(pos) = col_pos[j] {
                        entries.push((n_free + r, pos, g * col_s[pos] * row_s[r]));
                    }
                }
            }
            let Some(fac) = inertia::factor(size, entries.into_iter(), late) else {
                return Err(RejectReason::DualUnrecovered(
                    "sparse multiplier recovery factorization failed".into(),
                ));
            };
            let mut rhs = vec![0.; size];
            for (pos, &j) in free_cols.iter().enumerate() {
                rhs[pos] = -(f_eff[j] * col_s[pos]) / rhs_scale;
            }
            let mut sol = fac.solve(rhs.clone());
            if sol.iter().all(|v| v.is_finite()) {
                let mut res = rhs;
                for j in 0..n_free {
                    res[j] -= sol[j];
                }
                for (r, &k) in act_idx.iter().enumerate() {
                    let y = sol[n_free + r];
                    res[n_free + r] += LSQ_REG * y;
                    for &(j, g) in &row_entries[cand_rows[k].0] {
                        if let Some(pos) = col_pos[j] {
                            let a = g * col_s[pos] * row_s[r];
                            res[pos] -= a * y;
                            res[n_free + r] -= a * sol[pos];
                        }
                    }
                }
                let corr = fac.solve(res);
                if corr.iter().all(|v| v.is_finite()) {
                    for (s, c) in sol.iter_mut().zip(corr) {
                        *s += c;
                    }
                }
            }
            for (r, &k) in act_idx.iter().enumerate() {
                let v = sol[n_free + r] * rhs_scale * row_s[r];
                if !v.is_finite() {
                    return Err(RejectReason::DualUnrecovered(
                        "recovered multiplier is non-finite".into(),
                    ));
                }
                row_lam[k] = v;
            }
            // Trim pure float roundoff on zero-price rows without worsening any touched column.
            let mut rg: Vec<f64> = free_cols.iter().map(|&j| f_eff[j]).collect();
            let mut rg_den: Vec<f64> = free_cols.iter().map(|&j| f_eff[j].abs()).collect();
            for &k in &act_idx {
                let l = row_lam[k];
                if l != 0. {
                    for &(j, g) in &row_entries[cand_rows[k].0] {
                        if let Some(pos) = col_pos[j] {
                            rg[pos] += l * g;
                            rg_den[pos] += (l * g).abs();
                        }
                    }
                }
            }
            for (r, &k) in act_idx.iter().enumerate() {
                let l = row_lam[k];
                if l == 0. || sol[n_free + r].abs() > 1e-12 {
                    continue;
                }
                let ci = cand_rows[k].0;
                let harmless = row_entries[ci].iter().all(|&(j, g)| {
                    col_pos[j].is_none_or(|pos| {
                        let after = (rg[pos] - l * g).abs();
                        after <= rg[pos].abs() || after <= 1e-12 * rg_den[pos]
                    })
                });
                if harmless {
                    for &(j, g) in &row_entries[ci] {
                        if let Some(pos) = col_pos[j] {
                            rg[pos] -= l * g;
                        }
                    }
                    row_lam[k] = 0.;
                }
            }
        }

        let mut col_grad = f_eff.to_vec();
        let mut col_scale: Vec<f64> = f_eff.iter().map(|v| v.abs()).collect();
        for (k, &(ci, _, _)) in cand_rows.iter().enumerate() {
            let l = row_lam[k];
            if l != 0. {
                for &(j, g) in &row_entries[ci] {
                    col_grad[j] += l * g;
                    col_scale[j] += (l * g).abs();
                }
            }
        }
        Ok(MultiplierFit {
            row_lam,
            rhs_scale,
            col_grad,
            col_scale,
            weight,
        })
    }

    /// The same fit with every sign respected. The quick search in `recover_multipliers`
    /// lets go of a bound or row whose multiplier has the wrong sign and never takes it
    /// back. Where more bounds and rows meet than there are columns (every unit at its
    /// limit, ramps of zero width) the set it ends with can leave a gradient that a
    /// constraint let go too early would have carried. Here each one may return:
    /// pivoting on all wrong signs at once, and on a single one (which always ends)
    /// when their number stops falling. The result is checked like any other.
    #[allow(clippy::too_many_arguments)]
    fn signed_multipliers(
        &self,
        f_eff: &[f64],
        row_entries: &[Vec<(usize, f64)>],
        cand_rows: &[(usize, bool, f64)],
        touching: &[i8],
        mut active_rows: Vec<bool>,
        mut active_bound: Vec<i8>,
        late: &impl Fn(usize) -> bool,
    ) -> Option<(MultiplierFit, Vec<i8>)> {
        let n = self.p.cols.len();
        let size = n + cand_rows.len() + self.jac_pat.len();
        let (mut fewest, mut patience) = (usize::MAX, 3);
        for _ in 0..(SIGN_PIVOT_WORK / size).clamp(8, 400) {
            if late(0) {
                return None;
            }
            let fit = self
                .fit_multipliers(
                    f_eff,
                    row_entries,
                    cand_rows,
                    &active_rows,
                    &active_bound,
                    late,
                )
                .ok()?;
            let mut wrong = Vec::new();
            for j in (0..n).filter(|&j| touching[j] != 0) {
                let z = -f64::from(touching[j]) * fit.col_grad[j];
                let held = active_bound[j] != 0;
                if if held {
                    z < -1e-11 * fit.col_scale[j]
                } else {
                    z > 1e-9 * fit.col_scale[j]
                } {
                    wrong.push(j);
                }
            }
            for (k, &(ci, is_eq, want_sign)) in cand_rows.iter().enumerate() {
                if is_eq {
                    continue;
                }
                if if active_rows[k] {
                    let room = 1e-11 * (fit.rhs_scale / self.row_norm[ci].max(1e-300));
                    want_sign * fit.row_lam[k] < -room
                } else {
                    let (mut pull, mut size) = (0.0f64, 0.0f64);
                    for &(j, g) in &row_entries[ci] {
                        if active_bound[j] == 0 {
                            let w = fit.weight[j] * fit.weight[j];
                            pull += g * w * fit.col_grad[j];
                            size += (g * w).abs() * fit.col_scale[j];
                        }
                    }
                    want_sign * pull < -1e-9 * size
                } {
                    wrong.push(n + k);
                }
            }
            if wrong.is_empty() {
                return Some((fit, active_bound));
            }
            if wrong.len() < fewest {
                (fewest, patience) = (wrong.len(), 3);
            } else if patience > 0 {
                patience -= 1;
            } else {
                wrong.drain(..wrong.len() - 1);
            }
            for i in wrong {
                if i < n {
                    active_bound[i] = if active_bound[i] == 0 { touching[i] } else { 0 };
                } else {
                    active_rows[i - n] = !active_rows[i - n];
                }
            }
        }
        None
    }

    fn check_dual_and_complementarity(
        &self,
        dual: &RecoveredDuals,
        h_at_x: Option<&[f64]>,
        is_quad: bool,
        grad: &mut [f64],
        denom: &mut [f64],
    ) -> Option<RejectReason> {
        let n = self.p.cols.len();
        for (&(_, r), &l) in self.constrained.iter().zip(&dual.lambda) {
            if !l.is_finite() || (r.sense == "l" && l < 0.) || (r.sense == "g" && l > 0.) {
                return Some(RejectReason::MultiplierSign(format!(
                    "invalid multiplier {l:.3e} on row {}",
                    r.name
                )));
            }
        }
        for (j, v) in self.p.cols.iter().enumerate() {
            if !self.fixed[j]
                && (!dual.z_lo[j].is_finite()
                    || !dual.z_up[j].is_finite()
                    || dual.z_lo[j] < 0.
                    || dual.z_up[j] < 0.)
            {
                return Some(RejectReason::MultiplierSign(format!(
                    "invalid bound multiplier on {}",
                    v.name
                )));
            }
        }

        // Unaugmented dual denominator D_j = |f_j| + sum |lam_i J_ij| + |z_L,j| + |z_U,j|.
        let mut terms: Vec<Vec<f64>> = vec![Vec::new(); n];
        terms[0].push(self.sign);
        denom[0] += self.sign.abs();
        for (&[i, j], &g) in self.jac_pat.iter().zip(&self.jac) {
            let t = dual.lambda[i as usize] * g;
            if t != 0. {
                terms[j as usize].push(t);
                denom[j as usize] += t.abs();
            }
        }
        for (j, t_j) in terms.iter_mut().enumerate() {
            if !self.fixed[j] {
                if dual.z_lo[j] != 0. {
                    t_j.push(-dual.z_lo[j]);
                    denom[j] += dual.z_lo[j].abs();
                }
                if dual.z_up[j] != 0. {
                    t_j.push(dual.z_up[j]);
                    denom[j] += dual.z_up[j].abs();
                }
            }
            grad[j] = sum(t_j.iter().copied());
            if !grad[j].is_finite() || !denom[j].is_finite() {
                return Some(RejectReason::DualStationarity(format!(
                    "non-finite stationarity residual on {}",
                    self.p.cols[j].name
                )));
            }
        }

        // Objective-scale-invariant complementarity reference (never multiplied by shifted |x|).
        let mut rhs_curv = 0.0f64;
        if let Some(h) = h_at_x {
            for (&[i, j], &v) in self.hess_pat.iter().zip(h) {
                if i == j {
                    let j = j as usize;
                    if !self.fixed[j] {
                        let s = if self.rhs_scale[j] > 0. {
                            self.rhs_scale[j]
                        } else if is_quad {
                            self.row_scale[j]
                        } else {
                            0.
                        };
                        if s > 0. {
                            let c = (v * s * s).abs();
                            if c.is_finite() {
                                rhs_curv = rhs_curv.max(c);
                            }
                        }
                    }
                }
            }
        }
        let obj_comp_scale = self.x[0].abs().max(rhs_curv).max(
            (0..n)
                .filter(|&j| !self.fixed[j] && self.rhs_scale[j] > 0.)
                .map(|j| denom[j] * self.rhs_scale[j])
                .fold(0.0f64, f64::max),
        );
        for (ci, (&(_, r), &l)) in self.constrained.iter().zip(&dual.lambda).enumerate() {
            if r.sense == "e" || l == 0. {
                continue;
            }
            let slack = if r.sense == "l" {
                -self.values[ci]
            } else {
                self.values[ci]
            }
            .max(0.);
            let comp = l.abs() * slack;
            let row_lim = (1e-4 * self.row_peak[ci].max(self.row_norm[ci])).max(10. * TOL);
            let comp_lim =
                COMP_REL_TOL * obj_comp_scale.max(l.abs() * 64. * f64::EPSILON * self.row_peak[ci]);
            if slack > row_lim
                || (slack > 64. * f64::EPSILON * self.row_peak[ci] && comp > comp_lim)
            {
                return Some(RejectReason::Complementarity(format!(
                    "inequality {} fails complementarity (|lam*s| = {comp:.3e})",
                    r.name
                )));
            }
        }
        for (j, v) in self.p.cols.iter().enumerate() {
            if self.fixed[j] {
                continue;
            }
            for (z, bound, slack, side) in [
                (dual.z_lo[j], v.lo, (self.x[j] - v.lo).max(0.), "lower"),
                (dual.z_up[j], v.up, (v.up - self.x[j]).max(0.), "upper"),
            ] {
                if z <= 0. {
                    continue;
                }
                if !bound.is_finite() {
                    return Some(RejectReason::Complementarity(format!(
                        "{side} multiplier on unbounded column {}",
                        v.name
                    )));
                }
                let bref = bound
                    .abs()
                    .max(self.rhs_scale[j])
                    .max(self.row_scale[j].min(1.));
                let slack_lim = (1e-6 * bref)
                    .max(10. * TOL)
                    .max(64. * f64::EPSILON * bound.abs());
                let comp = z * slack;
                let comp_lim =
                    COMP_REL_TOL * obj_comp_scale.max(z * 64. * f64::EPSILON * bound.abs());
                if slack > slack_lim
                    || (slack > 64. * f64::EPSILON * bound.abs() && comp > comp_lim)
                {
                    return Some(RejectReason::Complementarity(format!(
                        "{side} bound on {} fails complementarity (z*s = {comp:.3e})",
                        v.name
                    )));
                }
            }
        }
        None
    }

    fn row_kink_op(&self, r: &Row) -> Option<&'static str> {
        if r.affine.is_some() || !has_nonsmooth_op(&r.folded) {
            return None;
        }
        let mut kink: Option<&'static str> = None;
        let _ = enclosure::original_with(&r.folded, self.x, |step, args| {
            match step {
                Step::Column(j) if !self.fixed[j] => {
                    let rad = 1e-6
                        * if self.phys_scale[j] > 0. {
                            self.phys_scale[j]
                        } else {
                            1e-3
                        };
                    let v = &self.p.cols[j];
                    let lo = (self.x[j] - rad).max(v.lo);
                    let hi = (self.x[j] + rad).min(v.up);
                    return Some(Some(Range::number(lo)?.hull(Range::number(hi)?)));
                }
                Step::Function("abs") => {
                    if let Some([a, b]) = args.first().and_then(Range::ends)
                        && a <= 0.
                        && b >= 0.
                    {
                        kink = Some("abs");
                    }
                }
                Step::Extremum(is_min) => {
                    if let (Some([a, b]), Some([c, d])) = (
                        args.first().and_then(Range::ends),
                        args.get(1).and_then(Range::ends),
                    ) && !(b < c || d < a)
                    {
                        kink = Some(if is_min { "min/smin" } else { "max/smax" });
                    }
                }
                Step::SmoothMin(_) => {
                    if let (Some([a, b]), Some([c, d]), Some([mlo, _])) = (
                        args.first().and_then(Range::ends),
                        args.get(1).and_then(Range::ends),
                        args.get(2).and_then(Range::ends),
                    ) && mlo <= 0.
                        && !(b < c || d < a)
                    {
                        kink = Some("smoothMin");
                    }
                }
                s if s.discontinuous() => {
                    if let Some([a, b]) = args.first().and_then(Range::ends)
                        && a != b
                    {
                        kink = Some("discontinuous");
                    }
                }
                _ => {}
            }
            Some(None)
        });
        kink
    }

    fn check_kinks(&self, lambda: &[f64], is_convex: bool) -> Option<(usize, String)> {
        if is_convex {
            return None;
        }
        for (ci, &(_, r)) in self.constrained.iter().enumerate() {
            if !(r.sense == "e" || self.is_obj_row(ci) || lambda[ci] != 0.) {
                continue;
            }
            if let Some(op) = self.row_kink_op(r) {
                return Some((
                    ci,
                    format!(
                        "row {} touches a non-smooth {op} kink inside the verification enclosure",
                        r.name
                    ),
                ));
            }
        }
        None
    }

    fn has_other_kinks(&self, lambda: &[f64], skip_ci: usize) -> bool {
        self.constrained.iter().enumerate().any(|(ci, &(_, r))| {
            ci != skip_ci
                && (r.sense == "e" || self.is_obj_row(ci) || lambda[ci] != 0.)
                && self.row_kink_op(r).is_some()
        })
    }

    fn check_underflow(&self, lambda: &[f64]) -> bool {
        for (ci, &(_, r)) in self.constrained.iter().enumerate() {
            if r.affine.is_some() || !(r.sense == "e" || self.is_obj_row(ci) || lambda[ci] != 0.) {
                continue;
            }
            let mut stack: Vec<f64> = Vec::new();
            for &step in &r.folded {
                match step {
                    Step::Number(v) => stack.push(v),
                    Step::Column(j) => stack.push(self.x.get(j).copied().unwrap_or(0.)),
                    Step::Absent(_) => stack.push(0.),
                    Step::Neg => {
                        if let Some(v) = stack.last_mut() {
                            *v = -*v;
                        }
                    }
                    Step::Function(name) => {
                        let Some(a) = stack.pop() else { break };
                        if name == "exp" && a < -700.0 && a.is_finite() {
                            return true;
                        }
                        stack.push(crate::arithmetic::call(name, &[a], r.line).unwrap_or(f64::NAN));
                    }
                    Step::Binary(op) => {
                        let (Some(b), Some(a)) = (stack.pop(), stack.pop()) else {
                            break;
                        };
                        if matches!(op, Op::Pow)
                            && a > 1.
                            && b < 0.
                            && b.is_finite()
                            && b * a.ln() < -700.0
                        {
                            return true;
                        }
                        stack.push(crate::arithmetic::binary(op, a, b, r.line).unwrap_or(f64::NAN));
                    }
                    Step::Extremum(is_min) => {
                        let (Some(b), Some(a)) = (stack.pop(), stack.pop()) else {
                            break;
                        };
                        stack.push(if is_min { a.min(b) } else { a.max(b) });
                    }
                    Step::SmoothMin(_) => {
                        let (Some(_), Some(b), Some(a)) = (stack.pop(), stack.pop(), stack.pop())
                        else {
                            break;
                        };
                        stack.push(a.min(b));
                    }
                }
            }
        }
        false
    }

    fn equations_determine(&self, late: &impl Fn(usize) -> bool) -> bool {
        let (n, m) = (self.p.cols.len(), self.constrained.len());
        let mut col_pos = vec![None; n];
        let mut n_free = 0usize;
        for (j, &f) in self.fixed.iter().enumerate() {
            if !f {
                col_pos[j] = Some(n_free);
                n_free += 1;
            }
        }
        if n_free == 0 {
            return true;
        }
        if self
            .constrained
            .iter()
            .filter(|(_, r)| r.sense == "e")
            .count()
            < n_free
        {
            return false;
        }
        let mut largest = vec![0f64; m];
        let mut slopes = Vec::new();
        for (&[i, j], &g) in self.jac_pat.iter().zip(&self.jac) {
            let (ci, j) = (i as usize, j as usize);
            if self.constrained[ci].1.sense == "e"
                && g != 0.
                && let Some(k) = col_pos[j]
            {
                let s = if self.row_scale[j] > 0. {
                    self.row_scale[j]
                } else {
                    1.
                };
                let v = g * s;
                largest[ci] = largest[ci].max(v.abs());
                slopes.push((ci, k, v));
            }
        }
        let (mut across, mut down) = (vec![0f64; m], vec![0f64; n_free]);
        for (ci, k, v) in &mut slopes {
            if largest[*ci] > 0. {
                *v /= largest[*ci];
                across[*ci] += v.abs();
                down[*k] += v.abs();
            }
        }
        let max_a = across.iter().copied().fold(0., f64::max);
        let max_d = down.iter().copied().fold(0., f64::max);
        let cutoff = f64::EPSILON * m.max(n) as f64 * max_a * max_d;
        let mut margin = 4. * cutoff.max(1e-14);
        for _ in 0..2 {
            let diag = (0..n_free + m).map(|i| (i, i, if i < n_free { margin } else { 1. }));
            let off = slopes.iter().map(|&(ci, k, v)| (n_free + ci, k, v));
            let Some(f) = inertia::factor(n_free + m, off.chain(diag), late) else {
                return false;
            };
            if f.negative != n_free {
                return false;
            }
            let err = f.error.iter().copied().fold(0., f64::max);
            if err < 0.25 && (margin - err) * (1. - err) > cutoff {
                return true;
            }
            margin = margin.max(8. * err);
        }
        false
    }

    fn hessian_at(&self, graph: &mut Program, x: &[f64], lambda: &[f64]) -> Option<Vec<f64>> {
        let mut h = vec![0.; self.hess_pat.len()];
        let ok = graph.hessian(x, lambda, &mut h);
        for (v, &[i, j]) in h.iter_mut().zip(&self.hess_pat) {
            if self.fixed[i as usize] || self.fixed[j as usize] {
                *v = 0.;
            }
        }
        (ok && h.iter().all(|v| v.is_finite())).then_some(h)
    }

    fn build_tangent(&self, h: &[f64], dual: &RecoveredDuals) -> TangentSpace {
        let (n, m) = (self.p.cols.len(), self.constrained.len());
        let (mut h_diag_abs, mut h_row_max) = (vec![0.0f64; n], vec![0.0f64; n]);
        for (&[i, j], &v) in self.hess_pat.iter().zip(h) {
            let av = v.abs();
            if i == j {
                h_diag_abs[i as usize] = av;
            }
            h_row_max[i as usize] = h_row_max[i as usize].max(av);
            h_row_max[j as usize] = h_row_max[j as usize].max(av);
        }
        let mut jac_col_max = vec![0.0f64; n];
        for (&[i, j], &g) in self.jac_pat.iter().zip(&self.jac) {
            if !self.is_obj_row(i as usize) {
                jac_col_max[j as usize] = jac_col_max[j as usize].max(g.abs());
            }
        }
        let base_scale = |j: usize| {
            if h_row_max[j] > 0. {
                self.x[j].abs().max(self.rhs_scale[j])
            } else {
                self.row_scale[j].max(self.phys_scale[j])
            }
        };
        let mut curv_active = 0.0f64;
        let mut curv_all = 0.0f64;
        for j in 0..n {
            if self.is_elim(j) {
                continue;
            }
            let s = base_scale(j);
            if h_diag_abs[j] > 0.
                && h_diag_abs[j].is_finite()
                && h_diag_abs[j] >= 1e-6 * h_row_max[j]
                && s >= 1e-24
                && s.is_finite()
            {
                let c = h_diag_abs[j] * s * s;
                if c > 0. && c.is_finite() {
                    curv_all = curv_all.max(c);
                    let ax = self.x[j].abs();
                    if ax >= 1e-24 && ax >= 1e-3 * self.rhs_scale[j] {
                        curv_active = curv_active.max(c);
                    }
                }
            }
        }
        let curv_ref = if curv_active > 0. {
            curv_active
        } else if curv_all > 0. {
            curv_all
        } else {
            1.0
        };
        let scale: Vec<f64> = (0..n)
            .map(|j| {
                let s = base_scale(j);
                let h_ok = h_diag_abs[j] > 0.
                    && h_diag_abs[j].is_finite()
                    && h_diag_abs[j] >= 1e-6 * h_row_max[j];
                if h_ok && s >= 1e-24 {
                    let c = h_diag_abs[j] * s * s;
                    if c > 1e5 * curv_ref {
                        let target = (curv_ref / h_diag_abs[j]).sqrt();
                        if target.is_finite() && target > 0. && target < s {
                            return target;
                        }
                    }
                }
                if s >= 1e-24 && s.is_finite() {
                    return s;
                }
                let h_s = if h_ok {
                    (curv_ref / h_diag_abs[j]).sqrt()
                } else if h_row_max[j] > 0. && h_row_max[j].is_finite() {
                    (curv_ref / h_row_max[j]).sqrt()
                } else {
                    f64::INFINITY
                };
                let j_s = if jac_col_max[j] > 0. && jac_col_max[j].is_finite() {
                    1.0 / jac_col_max[j]
                } else {
                    f64::INFINITY
                };
                let best = h_s.min(j_s);
                if best.is_finite() && best > 0. {
                    s.max(best)
                } else if s > 0. && s.is_finite() {
                    s
                } else {
                    1.
                }
            })
            .collect();

        let mut norms = vec![0f64; m];
        for (&[i, j], &g) in self.jac_pat.iter().zip(&self.jac) {
            let j = j as usize;
            if !self.is_elim(j) {
                norms[i as usize] = norms[i as usize].max((g * scale[j]).abs());
            }
        }
        let mut max_curv = 0.0f64;
        for (&[i, j], &v) in self.hess_pat.iter().zip(h) {
            let (a, b) = (i as usize, j as usize);
            if !self.is_elim(a) && !self.is_elim(b) {
                max_curv = max_curv.max((v * scale[a] * scale[b]).abs());
            }
        }
        for (j, &s) in scale.iter().enumerate() {
            if !self.is_elim(j) {
                max_curv = max_curv
                    .max((dual.z_lo[j] * s).abs())
                    .max((dual.z_up[j] * s).abs());
            }
        }
        for (ci, &norm) in norms.iter().enumerate() {
            if !self.is_obj_row(ci) && self.constrained[ci].1.sense != "e" {
                max_curv = max_curv.max((dual.lambda[ci] * norm).abs());
            }
        }
        let has_curv = max_curv > 0. && max_curv.is_finite();
        let curv_unit = if has_curv {
            max_curv.log2().round().exp2()
        } else {
            1.0
        };
        let eq_w = 1. / SOFT;
        let mut columns = vec![None; n];
        let mut diagonal = Vec::new();
        for j in 0..n {
            if self.is_elim(j) {
                continue;
            }
            columns[j] = Some(diagonal.len());
            let s = scale[j];
            let s_bd = s.max(self.row_scale[j]);
            let v = &self.p.cols[j];
            let bw = |z: f64, bound: f64| {
                if bound.is_finite() {
                    bound_weight(
                        (z * s * s) / (curv_unit * s_bd),
                        (self.x[j] - bound).abs() / s_bd,
                        eq_w,
                    )
                } else {
                    0.
                }
            };
            diagonal.push(bw(dual.z_lo[j], v.lo).max(bw(dual.z_up[j], v.up)));
        }
        let free = diagonal.len();
        let mut rows = vec![None; m];
        for (ci, &norm) in norms.iter().enumerate() {
            if norm == 0. || self.is_obj_row(ci) {
                continue;
            }
            let w = if self.constrained[ci].1.sense == "e" {
                eq_w
            } else {
                let true_slack = if self.constrained[ci].1.sense == "l" {
                    -self.values[ci]
                } else {
                    self.values[ci]
                }
                .max(0.);
                bound_weight(
                    (dual.lambda[ci].abs() * norm) / curv_unit,
                    true_slack / norm.max(self.row_norm[ci]),
                    eq_w,
                )
            };
            if w > 0. {
                rows[ci] = Some(diagonal.len());
                diagonal.push(1. / w);
            }
        }
        TangentSpace {
            columns,
            rows,
            norms,
            linear: vec![true; free],
            weak: vec![false; free],
            diagonal,
            free,
            scale,
            curv_unit,
            has_curv,
        }
    }

    fn abs_hessian_sums(&self, t: &TangentSpace, h: &[f64]) -> Vec<f64> {
        let mut sums = vec![0.; t.free];
        for (&[i, j], &v) in self.hess_pat.iter().zip(h) {
            if v == 0. {
                continue;
            }
            let (i, j) = (i as usize, j as usize);
            let scaled = (v * t.scale[i] * t.scale[j]).abs() / t.curv_unit;
            for k in [Some(i), (i != j).then_some(j)].into_iter().flatten() {
                if let Some(pos) = t.columns[k] {
                    sums[pos] += scaled;
                }
            }
        }
        sums
    }

    fn aside_point(&self, t: &TangentSpace, side: f64, chosen: impl Fn(usize) -> bool) -> Vec<f64> {
        let mut y = self.x.to_vec();
        for (j, s) in super::local::signs(self.x.len()).enumerate() {
            if !chosen(j) {
                continue;
            }
            let v = &self.p.cols[j];
            let step_s = if self.phys_scale[j] > 0. && self.phys_scale[j] < t.scale[j] {
                self.phys_scale[j]
            } else {
                t.scale[j]
            };
            let d = side * 10. * NEAR * step_s * s;
            let inside = v.lo <= self.x[j] + d && self.x[j] + d <= v.up;
            y[j] = (self.x[j] + if inside { d } else { -d }).clamp(v.lo, v.up);
        }
        y
    }

    fn factor_tangent(
        &self,
        t: &TangentSpace,
        h: &[f64],
        margin: &[f64],
        add_margin: bool,
        late: &impl Fn(usize) -> bool,
    ) -> Option<Factors> {
        let pos = |j: i32| Some((t.columns[j as usize]?, t.scale[j as usize]));
        let hess = self.hess_pat.iter().zip(h).filter_map(|(&[i, j], &v)| {
            if v == 0. {
                return None;
            }
            let ((a, s), (b, u)) = (pos(i)?, pos(j)?);
            Some((a, b, (v * s * u) / t.curv_unit))
        });
        let jaco = self
            .jac_pat
            .iter()
            .zip(&self.jac)
            .filter_map(|(&[i, j], &v)| {
                if v == 0. {
                    return None;
                }
                let (r, (b, s)) = (t.rows[i as usize]?, pos(j)?);
                Some((r, b, v * s / t.norms[i as usize]))
            });
        let diag = t
            .diagonal
            .iter()
            .zip(margin)
            .enumerate()
            .map(|(i, (&v, &m))| match t.linear.get(i) {
                Some(true) => (i, i, v + m),
                Some(false) => (i, i, if add_margin { v + m } else { v - m }),
                None => (i, i, -m),
            });
        inertia::factor(t.diagonal.len(), hess.chain(jaco).chain(diag), late)
    }

    fn factor_definite(
        &self,
        t: &TangentSpace,
        h: &[f64],
        floor: f64,
        late: &impl Fn(usize) -> bool,
    ) -> Option<Factors> {
        let size = t.diagonal.len();
        let mut margin = t.diagonal.clone();
        for (k, &sum) in self.abs_hessian_sums(t, h).iter().enumerate() {
            margin[k] = match (t.linear[k], t.weak[k]) {
                (true, _) => floor / size as f64,
                (_, true) if sum > 0. => floor.min(0.1 * sum),
                _ => floor,
            };
        }
        for _ in 0..2 {
            let f = self.factor_tangent(t, h, &margin, false, late)?;
            if f.negative != size - t.free {
                return None;
            }
            if f.error.iter().zip(&margin).all(|(e, m)| *e <= 0.5 * m) {
                return Some(f);
            }
            for (m, e) in margin.iter_mut().zip(&f.error) {
                *m = m.max(4. * e);
            }
            if margin
                .iter()
                .zip(&t.linear)
                .any(|(m, &lin)| lin && *m > floor)
            {
                return None;
            }
        }
        None
    }

    fn lagrangian_grad(
        &self,
        graph: &mut Program,
        x: &[f64],
        lambda: &[f64],
        dual: &RecoveredDuals,
    ) -> Option<Vec<f64>> {
        let mut jv = vec![0.; self.jac_pat.len()];
        if !graph.jacobian(x, &mut jv) || jv.iter().any(|v| !v.is_finite()) {
            return None;
        }
        let mut g = vec![0.; x.len()];
        g[0] = self.sign;
        for (&[i, j], &v) in self.jac_pat.iter().zip(&jv) {
            g[j as usize] += lambda[i as usize] * v;
        }
        for (j, gj) in g.iter_mut().enumerate() {
            if !self.fixed[j] {
                *gj += dual.z_up[j] - dual.z_lo[j];
            }
        }
        g.iter().all(|v| v.is_finite()).then_some(g)
    }

    fn eval_lagrangian(
        &self,
        graph: &mut Program,
        y: &[f64],
        lambda: &[f64],
    ) -> Option<(f64, f64)> {
        let mut v = vec![0.; self.constrained.len()];
        if !graph.constraints(y, &mut v) {
            return None;
        }
        let mut val = self.sign * y[0];
        let mut peak = val.abs();
        for (&l, &vi) in lambda.iter().zip(&v) {
            let term = l * vi;
            val += term;
            peak = peak.max(term.abs());
        }
        (val.is_finite() && peak.is_finite()).then_some((val, peak))
    }

    #[allow(clippy::too_many_arguments)]
    fn check_curvature_and_step(
        &self,
        graph: &mut Program,
        dual: &RecoveredDuals,
        grad: &[f64],
        denom: &[f64],
        grad_ulp: &[f64],
        unsettled: &[usize],
        inward_bound: &[bool],
        is_convex: bool,
        has_underflow: bool,
        late: &impl Fn(usize) -> bool,
        budget_reason: &Cell<Option<&'static str>>,
    ) -> Result<Option<&'static str>, RejectReason> {
        let n = self.p.cols.len();
        let Some(h) = self.hessian_at(graph, self.x, &dual.lambda) else {
            return Err(RejectReason::CurvatureOrDescent(
                "undefined Hessian at candidate".into(),
            ));
        };
        let mut t = self.build_tangent(&h, dual);
        if t.free == 0 {
            return if unsettled.is_empty() {
                Ok(None)
            } else {
                Err(RejectReason::DualStationarity(
                    "nonzero dual residual with no free tangent columns".into(),
                ))
            };
        }

        let y_aside = self.aside_point(&t, 1., |_| true);
        let sums = self.abs_hessian_sums(&t, &h);
        let other_sums = self
            .hessian_at(graph, &y_aside, &dual.lambda)
            .map(|ha| self.abs_hessian_sums(&t, &ha))
            .unwrap_or_else(|| sums.clone());
        let norm = sums.iter().copied().fold(0., f64::max);
        let floor = (2. * TOL).max(f64::EPSILON * t.diagonal.len() as f64 * norm);
        let mut nl_free = vec![false; t.free];
        for &[i, j] in &self.hess_pat {
            for k in [i as usize, j as usize] {
                if let Some(pos) = t.columns[k] {
                    nl_free[pos] = true;
                }
            }
        }
        for (k, (&a, &b)) in sums.iter().zip(&other_sums).enumerate() {
            t.linear[k] = !(has_underflow && nl_free[k]) && a == 0. && b == 0.;
            t.weak[k] = !t.linear[k] && a <= 4. * floor;
        }
        let mut h_diag = vec![0.0f64; n];
        for (&[i, j], &v) in self.hess_pat.iter().zip(&h) {
            if i == j {
                h_diag[i as usize] = v;
            }
        }
        if has_underflow && (0..t.free).any(|k| nl_free[k] && (sums[k] == 0. || t.weak[k])) {
            return Err(RejectReason::UnderflowOrAsymptote(
                "active nonlinear expression underflowed in float64 on curved column".into(),
            ));
        }
        if t.linear.contains(&true) {
            let mut other_j = vec![0.; self.jac.len()];
            if graph.jacobian(&y_aside, &mut other_j) {
                for (&[i, j], (&a, &b)) in self.jac_pat.iter().zip(self.jac.iter().zip(&other_j)) {
                    let lin = t.columns[j as usize].is_some_and(|k| t.linear[k]);
                    if let Some(row) = t.rows[i as usize]
                        && lin
                        && (a - b).abs() > 1e-12 * a.abs().max(b.abs())
                    {
                        t.diagonal[row] = 1. / SOFT;
                    }
                }
            }
        }

        let cone_dir: Vec<i8> = (0..n)
            .map(|j| {
                if self.fixed[j] {
                    return 0;
                }
                let v = &self.p.cols[j];
                let lo = v.lo.is_finite()
                    && (self.x[j] - v.lo) <= 1e-12 * v.lo.abs().max(self.row_scale[j]);
                let up = v.up.is_finite()
                    && (v.up - self.x[j]) <= 1e-12 * v.up.abs().max(self.row_scale[j]);
                match (lo, up) {
                    (true, false) => 1,
                    (false, true) => -1,
                    _ => 0,
                }
            })
            .collect();
        let copositive_h = |h_in: &[f64]| -> Option<Vec<f64>> {
            let mut changed = false;
            let out: Vec<f64> = self
                .hess_pat
                .iter()
                .zip(h_in)
                .map(|(&[i, j], &v)| {
                    let (a, b) = (i as usize, j as usize);
                    if a != b
                        && cone_dir[a] != 0
                        && cone_dir[b] != 0
                        && f64::from(cone_dir[a]) * f64::from(cone_dir[b]) * v > 0.
                    {
                        changed = true;
                        0.
                    } else {
                        v
                    }
                })
                .collect();
            changed.then_some(out)
        };

        let h_copos = copositive_h(&h);
        let fine_floor = (1e-9 * norm).max(f64::EPSILON * t.diagonal.len() as f64 * norm);
        let active_factors = self
            .factor_definite(&t, &h, floor, late)
            .or_else(|| {
                h_copos
                    .as_ref()
                    .and_then(|hc| self.factor_definite(&t, hc, floor, late))
            })
            .or_else(|| {
                (fine_floor < floor)
                    .then(|| self.factor_definite(&t, &h, fine_floor, late))
                    .flatten()
            });
        if let Some(why) = budget_reason.get() {
            return Ok(Some(why));
        }

        // Objective-scale-invariant curvature + linear-objective energy (never pinned to 1.0).
        let mut lin_energy = 0.0f64;
        if let Some((obj_ci, coef)) = self.own_obj {
            let obj_lam = (-self.sign / coef).abs();
            for (&[i, j], &g) in self.jac_pat.iter().zip(&self.jac) {
                let j = j as usize;
                if i as usize == obj_ci
                    && j != 0
                    && t.columns[j].is_some_and(|k| t.linear[k])
                    && !self.fixed[j]
                {
                    lin_energy = lin_energy.max(obj_lam * (g * self.x[j]).abs());
                }
            }
        }
        // For non-quadratic vanishing-Hessian minima (e.g. x^4 near 0 inside a finite box),
        // measure local higher-order curvature growth per column when H(y_box) >> H(x).
        let mut flat_box_energy = 0.0f64;
        let mut flat_col_span = vec![0.0f64; n];
        if !graph.quadratic() {
            let mut y_box = self.x.to_vec();
            let mut probed = Vec::new();
            for j in 0..n {
                if self.is_elim(j) || h_diag[j] < 0. || t.columns[j].is_none_or(|k| t.linear[k]) {
                    continue;
                }
                let v = &self.p.cols[j];
                let span = v.up - v.lo;
                if span.is_finite() && span > 0. && self.x[j].abs() <= 1e-3 * span {
                    let step = 0.1 * span;
                    let cand = if self.x[j] + step <= v.up {
                        self.x[j] + step
                    } else if self.x[j] - step >= v.lo {
                        self.x[j] - step
                    } else {
                        continue;
                    };
                    y_box[j] = cand;
                    probed.push((j, step, span));
                }
            }
            if !probed.is_empty()
                && let Some(hb) = self.hessian_at(graph, &y_box, &dual.lambda)
            {
                let mut hb_diag = vec![0.0f64; n];
                for (&[i, j], &val) in self.hess_pat.iter().zip(&hb) {
                    if i == j {
                        hb_diag[i as usize] = val;
                    }
                }
                for (j, step, span) in probed {
                    if hb_diag[j] > 0. && hb_diag[j] > 100. * h_diag[j] && hb_diag[j].is_finite() {
                        flat_box_energy = flat_box_energy.max(hb_diag[j] * step * step);
                        flat_col_span[j] = span;
                    }
                }
            }
        }
        // Compute equation- and Hessian-linked per-column scales (never leaking an
        // unrelated variable's scale or vanishing-curvature span into another block).
        let mut linked_scale = t.scale.clone();
        let mut linked_x: Vec<f64> = self.x.iter().map(|v| v.abs()).collect();
        let mut row_max_s = vec![0.0f64; self.constrained.len()];
        let mut row_max_x = vec![0.0f64; self.constrained.len()];
        let mut row_max_flat = vec![0.0f64; self.constrained.len()];
        for &[i, j] in &self.jac_pat {
            let (ci, j) = (i as usize, j as usize);
            if !self.is_obj_row(ci) && !self.fixed[j] {
                row_max_s[ci] = row_max_s[ci].max(t.scale[j]);
                row_max_x[ci] = row_max_x[ci].max(self.x[j].abs());
                row_max_flat[ci] = row_max_flat[ci].max(flat_col_span[j]);
            }
        }
        for &[i, j] in &self.jac_pat {
            let (ci, j) = (i as usize, j as usize);
            if !self.is_obj_row(ci) && !self.fixed[j] {
                linked_scale[j] = linked_scale[j].max(row_max_s[ci]);
                linked_x[j] = linked_x[j].max(row_max_x[ci]);
                flat_col_span[j] = flat_col_span[j].max(row_max_flat[ci]);
            }
        }
        let base_s = linked_scale.clone();
        let base_x = linked_x.clone();
        let base_flat = flat_col_span.clone();
        for (&[i, j], &val) in self.hess_pat.iter().zip(&h) {
            let (a, b) = (i as usize, j as usize);
            if a != b && val != 0. && !self.fixed[a] && !self.fixed[b] {
                linked_scale[a] = linked_scale[a].max(base_s[b]);
                linked_scale[b] = linked_scale[b].max(base_s[a]);
                linked_x[a] = linked_x[a].max(base_x[b]);
                linked_x[b] = linked_x[b].max(base_x[a]);
                flat_col_span[a] = flat_col_span[a].max(base_flat[b]);
                flat_col_span[b] = flat_col_span[b].max(base_flat[a]);
            }
        }
        let curv_scale = if t.has_curv {
            t.curv_unit.max(lin_energy).max(flat_box_energy)
        } else {
            lin_energy.max(flat_box_energy).max(self.x[0].abs()).max(
                (0..n)
                    .filter(|&j| !self.fixed[j])
                    .map(|j| denom[j] * self.phys_scale[j])
                    .fold(0.0f64, f64::max),
            )
        };

        if let Some(factors) = active_factors {
            return self
                .check_definite_step(
                    graph,
                    dual,
                    grad,
                    denom,
                    grad_ulp,
                    unsettled,
                    inward_bound,
                    is_convex,
                    has_underflow,
                    &t,
                    &h,
                    h_copos.as_deref(),
                    &h_diag,
                    floor,
                    curv_scale,
                    &flat_col_span,
                    &linked_scale,
                    &linked_x,
                    &factors,
                    &copositive_h,
                    late,
                )
                .map(|()| None);
        }

        // Not strictly positive definite at `floor`: check unshifted PSD vs negative curvature
        // using only roundoff-level regularization (never a macroscopic +1e-6 shift).
        if has_underflow {
            return Err(RejectReason::UnderflowOrAsymptote(
                "active nonlinear expression underflowed in float64 at flat point".into(),
            ));
        }
        let size = t.diagonal.len();
        let eps_reg = (64. * f64::EPSILON * size as f64 * norm).max(1e-14 * norm);
        let mut reg_margin = t.diagonal.clone();
        reg_margin
            .iter_mut()
            .take(t.free)
            .for_each(|m| *m = eps_reg);
        for (ci, pos) in t.rows.iter().enumerate() {
            if let Some(r) = *pos
                && self.constrained[ci].1.sense == "e"
            {
                reg_margin[r] = 0.;
            }
        }
        let f_reg = self.factor_tangent(
            &t,
            h_copos.as_deref().unwrap_or(&h),
            &reg_margin,
            true,
            late,
        );
        if let Some(why) = budget_reason.get() {
            return Ok(Some(why));
        }
        if f_reg.as_ref().is_some_and(|f| f.negative > size - t.free) {
            // Soft bound penalties in `factor_tangent` can leak negative curvature from
            // bound-pinned columns; verify on the exact critical cone when small enough.
            if !inward_bound.contains(&true)
                && t.free <= DENSE_LIMIT
                && self.constrained.len() <= DENSE_LIMIT
                && self.dense_reduced_check(graph, dual, grad, denom, grad_ulp, &t, &h, curv_scale)
            {
                return Ok(None);
            }
            return Err(RejectReason::CurvatureOrDescent(
                "strictly negative reduced curvature detected".into(),
            ));
        }
        let reg_psd = norm == 0. || f_reg.as_ref().is_some_and(|f| f.negative == size - t.free);
        let proven_convex_qp = graph.quadratic()
            && reg_psd
            && (is_convex
                || crate::proof::curvature::convex_objective(self.p, self.sign < 0., || late(0)));

        let material_unsettled: Vec<usize> = unsettled
            .iter()
            .copied()
            .filter(|&j| {
                if inward_bound[j] {
                    return true;
                }
                let ls = linked_scale[j];
                if grad[j].abs() <= 1e-24 * curv_scale
                    || (self.x[j].abs() <= 1e-18 * ls.max(1e-12)
                        && grad[j].abs() <= 1e-18 * curv_scale)
                {
                    return false;
                }
                if proven_convex_qp {
                    if h_diag[j] > 0. {
                        let dj = -grad[j] / h_diag[j];
                        let xn = self.x[j] + dj;
                        let gap = 0.5 * grad[j] * grad[j] / h_diag[j];
                        let pure_z = xn.abs() <= 1e-2 * dj.abs()
                            && dj.abs() <= 1e-7 * ls.max(1e-12)
                            && gap <= 1e-10 * curv_scale;
                        let ds = self.x[j].abs().max(xn.abs()).max(self.row_scale[j]);
                        if gap <= TOL * curv_scale
                            && (pure_z || (ds > 0. && dj.abs() <= STEP_REL_TOL * ds))
                        {
                            return false;
                        }
                    } else if grad[j].abs() * self.row_scale[j].max(self.x[j].abs())
                        <= 1e-10 * curv_scale
                    {
                        return false;
                    }
                }
                true
            })
            .collect();

        // For small/medium problems without proven negative curvature, check the exact
        // dense reduced Hessian on the critical cone (handles redundant equalities cleanly).
        if !inward_bound.contains(&true)
            && t.free <= DENSE_LIMIT
            && self.constrained.len() <= DENSE_LIMIT
            && self.dense_reduced_check(graph, dual, grad, denom, grad_ulp, &t, &h, curv_scale)
        {
            return Ok(None);
        }
        if !material_unsettled.is_empty() {
            return Err(RejectReason::DualStationarity(format!(
                "unsettled dual stationarity on {} without strict positive curvature",
                self.p.cols[material_unsettled[0]].name
            )));
        }
        if is_convex
            || proven_convex_qp
            || t.linear.iter().all(|&l| l)
            || (self.x[0].abs() <= 1e-24 * curv_scale.max(1e-24)
                && self.own_obj.is_some_and(|(ci, coef)| {
                    is_sum_of_squares_objective(self.constrained[ci].1, -self.sign / coef)
                }))
        {
            return Ok(None);
        }
        self.check_flat_higher_order(graph, dual, &t, &sums, floor, reg_psd, late, budget_reason)
    }

    #[allow(clippy::too_many_arguments)]
    fn check_definite_step(
        &self,
        graph: &mut Program,
        dual: &RecoveredDuals,
        grad: &[f64],
        denom: &[f64],
        grad_ulp: &[f64],
        unsettled: &[usize],
        inward_bound: &[bool],
        is_convex: bool,
        has_underflow: bool,
        t: &TangentSpace,
        h: &[f64],
        h_copos: Option<&[f64]>,
        h_diag: &[f64],
        floor: f64,
        curv_scale: f64,
        flat_col_span: &[f64],
        linked_scale: &[f64],
        linked_x: &[f64],
        factors: &Factors,
        copositive_h: &impl Fn(&[f64]) -> Option<Vec<f64>>,
        late: &impl Fn(usize) -> bool,
    ) -> Result<(), RejectReason> {
        let n = self.p.cols.len();
        if has_underflow && t.weak.contains(&true) {
            return Err(RejectReason::UnderflowOrAsymptote(
                "active nonlinear expression underflowed in float64 on weak-curvature column"
                    .into(),
            ));
        }
        let mut slope = vec![0.; t.diagonal.len()];
        for (j, pos) in t.columns.iter().enumerate() {
            if let Some(k) = *pos {
                slope[k] = (grad[j] * t.scale[j]) / t.curv_unit;
            }
        }
        // Try exact unshifted Newton system (0 on linear columns) first so coupled linear
        // variables do not damp weakly-curved Newton steps; fall back to shifted linear diag.
        let unshifted_exact: Vec<f64> = (0..t.diagonal.len())
            .map(|i| if i < t.free { 0. } else { t.diagonal[i] })
            .collect();
        let step_fac = self
            .factor_tangent(t, h_copos.unwrap_or(h), &unshifted_exact, false, late)
            .filter(|f| f.negative == t.diagonal.len() - t.free)
            .or_else(|| {
                let unshifted_lin: Vec<f64> = (0..t.diagonal.len())
                    .map(|i| match t.linear.get(i) {
                        Some(true) => LSQ_REG,
                        Some(false) => 0.,
                        None => t.diagonal[i],
                    })
                    .collect();
                self.factor_tangent(t, h_copos.unwrap_or(h), &unshifted_lin, false, late)
            });
        let solver = step_fac.as_ref().unwrap_or(factors);
        let mut step = solver.solve(slope.iter().map(|g| -g).collect());
        if step.iter().any(|v| !v.is_finite()) {
            return Err(RejectReason::NewtonStepOrAsymptote(
                "non-finite Newton step in tangent space".into(),
            ));
        }
        let z_ulp = 64. * f64::EPSILON * self.x[0].abs();
        let dec_tol = (TOL * curv_scale).max(z_ulp);
        let mut decrement =
            -0.5 * t.curv_unit * step.iter().zip(&slope).map(|(d, g)| d * g).sum::<f64>();
        let mut convex_box = vec![false; n];
        if is_convex {
            let (mut capped, mut all_ok) = (0.0f64, true);
            for (j, pos) in t.columns.iter().enumerate() {
                let Some(k) = *pos else { continue };
                let d = step[k] * t.scale[j];
                let raw_j = -0.5 * grad[j] * d;
                let v = &self.p.cols[j];
                let span = v.up - v.lo;
                let cap_and_gap = if grad[j] > 0.
                    && v.lo.is_finite()
                    && (self.x[j] + d < v.lo || t.linear[k])
                {
                    let gap = (self.x[j] - v.lo).max(0.);
                    Some((grad[j] * gap, gap))
                } else if grad[j] < 0. && v.up.is_finite() && (self.x[j] + d > v.up || t.linear[k])
                {
                    let gap = (v.up - self.x[j]).max(0.);
                    Some(((-grad[j]) * gap, gap))
                } else {
                    None
                };
                if let Some((c, gap)) = cap_and_gap {
                    capped += c.min(raw_j.max(0.));
                    let room_ok = !span.is_finite() || gap <= 1e-2 * span;
                    if c <= 0.1 * dec_tol && room_ok && !inward_bound[j] {
                        convex_box[j] = true;
                    }
                } else if raw_j.is_finite() {
                    capped += raw_j;
                } else {
                    all_ok = false;
                }
            }
            if all_ok && (!decrement.is_finite() || decrement > dec_tol) {
                decrement = capped;
            }
        }
        if convex_box.contains(&true) {
            let mut adj_slope = slope;
            for (j, pos) in t.columns.iter().enumerate() {
                if convex_box[j]
                    && let Some(k) = *pos
                {
                    adj_slope[k] = 0.;
                }
            }
            let adj = solver.solve(adj_slope.iter().map(|g| -g).collect());
            if adj.iter().all(|v| v.is_finite()) {
                step = adj;
            }
        }
        if !decrement.is_finite() || decrement > dec_tol {
            return Err(RejectReason::NewtonStepOrAsymptote(format!(
                "Newton decrement {decrement:.3e} exceeds tolerance"
            )));
        }

        let mut dx = vec![0.; n];
        for (j, pos) in t.columns.iter().enumerate() {
            let Some(k) = *pos else { continue };
            let d = step[k] * t.scale[j];
            dx[j] = d;
            if d == 0. || convex_box[j] {
                continue;
            }
            let is_unsettled = unsettled.contains(&j);
            let xn = self.x[j] + d;
            let v = &self.p.cols[j];
            let ls = linked_scale[j];
            let lx = linked_x[j];
            let fspan = flat_col_span[j];
            let bd_ref = |bound: f64| {
                let span = v.up - v.lo;
                let s_span = if span.is_finite() && span > 0. {
                    let s_ref = if h_diag[j] > 0. {
                        ls.max((curv_scale / h_diag[j]).sqrt())
                    } else {
                        ls
                    };
                    span.min(s_ref)
                } else {
                    ls
                };
                bound
                    .abs()
                    .max(self.row_scale[j])
                    .max(t.scale[j])
                    .max(s_span)
            };
            let col_curv = h_diag[j].abs() * t.scale[j] * t.scale[j];
            let skip = !inward_bound[j]
                && ((self.x[j].abs() <= 1e-18 * ls.max(1e-12) && d.abs() <= 1e-18 * ls.max(1e-12))
                    || ((xn.abs() <= 1e-2 * d.abs() || xn.abs() <= 64. * f64::EPSILON)
                        && ((h_diag[j] > 0.
                            && 0.5 * h_diag[j] * d * d <= z_ulp
                            && d.abs() <= 1e-6 * self.row_scale[j].max(1.0))
                            || (decrement <= z_ulp && decrement <= 1e-10 * curv_scale)
                            || (decrement <= 1e-20 * curv_scale
                                && (v.up - v.lo).is_finite()
                                && d.abs() <= 1e-10 * (v.up - v.lo))))
                    || (xn.abs() <= 1e-2 * d.abs()
                        && decrement <= 1e-10 * curv_scale
                        && d.abs() <= 1e-6 * ls.max(self.row_scale[j]).max(fspan))
                    || (decrement <= 1e-8 * curv_scale
                        && ((v.lo.is_finite()
                            && xn <= v.lo + 1e-12 * d.abs()
                            && (self.x[j] - v.lo) <= 1e-4 * bd_ref(v.lo))
                            || (v.up.is_finite()
                                && xn >= v.up - 1e-12 * d.abs()
                                && (v.up - self.x[j]) <= 1e-4 * bd_ref(v.up))))
                    || (!is_unsettled
                        && (t.linear[k]
                            || (grad_ulp[j] > 0.
                                && grad[j].abs() <= grad_ulp[j]
                                && (xn.abs() <= 1e-2 * d.abs()
                                    || xn.abs() <= 64. * f64::EPSILON)
                                && h_diag[j] > 0.
                                && 0.5 * h_diag[j] * d * d <= z_ulp
                                && d.abs()
                                    <= 1e-6 * self.x[j].abs().max(self.row_scale[j]).max(1.0))
                            || (grad[j].abs() <= 1e-11 * denom[j]
                                && d.abs() <= 1e-12 * t.scale[j].max(self.row_scale[j]))
                            || (grad[j].abs() <= 1e-9 * denom[j]
                                && (d.abs() <= 1e-18 * ls.max(1e-12)
                                    || d.abs() <= 1e-9 * self.row_scale[j].max(1e-3 * lx)))))
                    || (is_unsettled
                        && fspan > 0.
                        && self.x[j] != 0.
                        && xn.abs() < self.x[j].abs()
                        && ((decrement <= 1e-10 * curv_scale
                            && col_curv <= 1e-3 * curv_scale
                            && d.abs() <= 1e-3 * ls.max(fspan))
                            || decrement <= z_ulp)));
            if skip {
                continue;
            }
            let ds = self.x[j].abs().max(xn.abs()).max(self.row_scale[j]);
            if ds == 0. || d.abs() > STEP_REL_TOL * ds {
                return Err(RejectReason::NewtonStepOrAsymptote(format!(
                    "relative Newton step {:.3e} on {} is too large",
                    d.abs() / ds.max(f64::MIN_POSITIVE),
                    v.name
                )));
            }
        }
        for &j in unsettled {
            if inward_bound[j] && dx[j] != 0. {
                let ds = self.x[j].abs().max((self.x[j] + dx[j]).abs());
                if ds == 0. || dx[j].abs() > 1e-6 * ds {
                    return Err(RejectReason::DualStationarity(format!(
                        "wrong-sign bound multiplier allows inward descent on {}",
                        self.p.cols[j].name
                    )));
                }
            }
        }

        // Multi-step neighborhood check at y4 = clip(x + 4 * dx).
        let mut y4 = self.x.to_vec();
        let mut moved = false;
        let mut clamped = vec![false; n];
        for j in 0..n {
            if dx[j] != 0. {
                let raw = self.x[j] + 4. * dx[j];
                y4[j] = raw.clamp(self.p.cols[j].lo, self.p.cols[j].up);
                clamped[j] = y4[j] != raw;
                moved |= y4[j] != self.x[j];
            }
        }
        if moved {
            let mut h4 = self.hessian_at(graph, &y4, &dual.lambda);
            if h4.is_none() {
                let mut pulled = false;
                for (j, yj) in y4.iter_mut().enumerate() {
                    let v = &self.p.cols[j];
                    if (*yj == v.lo && self.x[j] > v.lo) || (*yj == v.up && self.x[j] < v.up) {
                        *yj = 0.5 * (self.x[j] + *yj);
                        pulled = true;
                    }
                }
                if pulled {
                    h4 = self.hessian_at(graph, &y4, &dual.lambda);
                }
            }
            let Some(h4) = h4 else {
                return Err(RejectReason::CurvatureOrDescent(
                    "Hessian undefined at 4x Newton step".into(),
                ));
            };
            let soft_floor = (2. * SOFT).min(floor);
            let ok_at = |hm: &[f64]| {
                self.factor_definite(t, hm, floor, late).is_some()
                    || self.factor_definite(t, hm, soft_floor, late).is_some()
            };
            if !(graph.quadratic() || ok_at(&h4) || copositive_h(&h4).is_some_and(|hc| ok_at(&hc)))
            {
                return Err(RejectReason::CurvatureOrDescent(
                    "reduced curvature fails to stay positive 4 Newton steps away".into(),
                ));
            }
            let open_unsettled: Vec<usize> = (0..n)
                .filter(|&j| {
                    let Some(k) = t.columns[j] else {
                        return false;
                    };
                    if inward_bound[j]
                        || clamped[j]
                        || convex_box[j]
                        || grad[j] * (y4[j] - self.x[j]) >= 0.
                    {
                        return false;
                    }
                    if unsettled.contains(&j) {
                        return true;
                    }
                    // Also require sign reversal for material steps when cancellation
                    // (`grad_ulp[j]`) was the only reason `j` was excluded from `unsettled`.
                    !graph.quadratic()
                        && !t.linear[k]
                        && grad[j].abs() > DUAL_REL_TOL * denom[j]
                        && dx[j].abs()
                            > 1e-12 * self.x[j].abs().max(self.row_scale[j]).max(t.scale[j])
                        && dx[j].abs() > 64. * f64::EPSILON * self.x[j].abs()
                })
                .collect();
            if !open_unsettled.is_empty() {
                let mut lam4 = dual.lambda.clone();
                let mut lam1 = dual.lambda.clone();
                for (ci, pos) in t.rows.iter().enumerate() {
                    if let Some(r) = *pos {
                        let dl = step[r] * t.curv_unit / t.norms[ci];
                        lam4[ci] += 4. * dl;
                        lam1[ci] += dl;
                    }
                }
                let any_clamped = clamped.contains(&true) || convex_box.contains(&true);
                let y4_eval: Cow<'_, [f64]> = if any_clamped {
                    Cow::Owned(
                        (0..n)
                            .map(|j| {
                                if clamped[j] || convex_box[j] {
                                    self.x[j]
                                } else {
                                    y4[j]
                                }
                            })
                            .collect(),
                    )
                } else {
                    Cow::Borrowed(&y4)
                };
                let Some(g4) = self.lagrangian_grad(graph, &y4_eval, &lam4, dual) else {
                    return Err(RejectReason::NewtonStepOrAsymptote(
                        "gradient undefined at 4x Newton step".into(),
                    ));
                };
                // Check unclamped dot product (excluding bound-stopped columns whose linear
                // slopes do not flip at the boundary) AND each open unsettled column separately
                // so a strong mode cannot mask an asymptote in another coordinate.
                let open_dot: f64 = (0..n)
                    .filter(|&j| !clamped[j] && !convex_box[j])
                    .map(|j| g4[j] * (y4_eval[j] - self.x[j]))
                    .sum();
                let open_dir0: f64 = (0..n)
                    .filter(|&j| !clamped[j] && !convex_box[j])
                    .map(|j| grad[j] * (y4_eval[j] - self.x[j]))
                    .sum();
                if open_dir0 < 0. && open_dot < 0. {
                    return Err(RejectReason::NewtonStepOrAsymptote(
                        "gradient does not reverse sign along 4x Newton step (asymptote or non-minimizer)".into(),
                    ));
                }
                let g1 = self.lagrangian_grad(graph, &y4_eval, &lam1, dual);
                for &j in &open_unsettled {
                    let dj = y4_eval[j] - self.x[j];
                    let coupled_to_clamped = any_clamped
                        && (self.hess_pat.iter().any(|&[a, b]| {
                            let (a, b) = (a as usize, b as usize);
                            (a == j && (clamped[b] || convex_box[b]))
                                || (b == j && (clamped[a] || convex_box[a]))
                        }) || self.jac_pat.iter().any(|&[i, c]| {
                            t.rows[i as usize].is_some()
                                && c as usize == j
                                && self.jac_pat.iter().any(|&[i2, c2]| {
                                    i2 == i && (clamped[c2 as usize] || convex_box[c2 as usize])
                                })
                        }));
                    let tol_j = 16. * f64::EPSILON * denom[j] * dj.abs();
                    let still_neg_4 = g4[j] * dj < -tol_j;
                    let still_neg_1 = g1.as_ref().is_none_or(|g| g[j] * dj < -tol_j);
                    if !coupled_to_clamped && still_neg_4 && still_neg_1 {
                        return Err(RejectReason::NewtonStepOrAsymptote(format!(
                            "gradient on {} does not reverse sign along 4x Newton step (asymptote or non-minimizer)",
                            self.p.cols[j].name
                        )));
                    }
                }
            }
        } else if unsettled
            .iter()
            .any(|&j| dx[j].abs() > 1e-6 * linked_scale[j].max(1e-12))
        {
            return Err(RejectReason::NewtonStepOrAsymptote(
                "unsettled gradient has macroscopic step below float resolution".into(),
            ));
        }
        if t.weak.contains(&true) {
            let is_weak = |j: usize| t.columns[j].is_some_and(|k| t.weak[k]);
            for side in [1., -1.] {
                let ys = self.aside_point(t, side, is_weak);
                let Some(hs) = self.hessian_at(graph, &ys, &dual.lambda) else {
                    return Err(RejectReason::CurvatureOrDescent(
                        "Hessian undefined beside weak column".into(),
                    ));
                };
                if self.factor_definite(t, &hs, floor, late).is_none() {
                    return Err(RejectReason::CurvatureOrDescent(
                        "weak-curvature column loses PD nearby".into(),
                    ));
                }
            }
        }
        // If gradient cancellation noise (`grad_ulp[j]`) masks `grad[j]` and implies a
        // material Newton uncertainty step `u_step = grad_ulp[j] / H_jj`, verify that
        // diagonal curvature persists in [0.5, 2.0]*H_jj across `x ± u_step` and (when `j`
        // appears only in the explicit objective row) verify via 448-bit MPFR that neither
        // `x ± 4*u_step` yields strict descent.
        if !graph.quadratic() {
            let obj_base = self.own_obj.and_then(|(obj_ci, coef)| {
                let row = self.constrained[obj_ci].1;
                let r0 = enclosure::original(&row.folded, self.x)?;
                Some((obj_ci, row, -(self.sign / coef), r0))
            });
            for (j, pos) in t.columns.iter().enumerate() {
                let Some(k) = *pos else { continue };
                if t.linear[k]
                    || grad_ulp[j] <= 0.
                    || grad[j].abs() > grad_ulp[j]
                    || h_diag[j] <= 0.
                {
                    continue;
                }
                let u_step = grad_ulp[j] / h_diag[j];
                if !u_step.is_finite() || u_step <= 64. * f64::EPSILON * self.x[j].abs() {
                    continue;
                }
                let v = &self.p.cols[j];
                for side in [1.0f64, -1.0] {
                    let target = (self.x[j] + side * u_step).clamp(v.lo, v.up);
                    if target == self.x[j] {
                        continue;
                    }
                    let mut yu = self.x.to_vec();
                    yu[j] = target;
                    let Some(hu) = self.hessian_at(graph, &yu, &dual.lambda) else {
                        return Err(RejectReason::NewtonStepOrAsymptote(format!(
                            "Hessian undefined across gradient-uncertainty step on {}",
                            v.name
                        )));
                    };
                    let mut hjj = 0.0f64;
                    for (&[a, b], &val) in self.hess_pat.iter().zip(&hu) {
                        if a as usize == j && b as usize == j {
                            hjj = val;
                            break;
                        }
                    }
                    if !hjj.is_finite() || hjj < 0.5 * h_diag[j] {
                        return Err(RejectReason::NewtonStepOrAsymptote(format!(
                            "curvature unstable across gradient-uncertainty step on {}",
                            v.name
                        )));
                    }
                }
                if let Some((obj_ci, obj_row, obj_dir, [r0_lo, r0_hi])) = obj_base {
                    let in_other_row = self
                        .jac_pat
                        .iter()
                        .any(|&[ci, col]| ci as usize != obj_ci && col as usize == j);
                    if !in_other_row {
                        let probe_d = (4.0 * u_step).max(4.0 * dx[j].abs());
                        for side in [1.0f64, -1.0] {
                            let target = self.x[j] + side * probe_d;
                            if !target.is_finite() || target < v.lo || target > v.up {
                                continue;
                            }
                            let mut yu = self.x.to_vec();
                            yu[j] = target;
                            if let Some([r1_lo, r1_hi]) = enclosure::original(&obj_row.folded, &yu)
                            {
                                let strict_descent = if obj_dir > 0. {
                                    r1_hi < r0_lo
                                } else {
                                    r1_lo > r0_hi
                                };
                                if strict_descent {
                                    return Err(RejectReason::NewtonStepOrAsymptote(format!(
                                        "directed MPFR objective decreases across gradient-uncertainty step on {}",
                                        v.name
                                    )));
                                }
                            }
                        }
                    }
                }
            }
        }
        Ok(())
    }

    /// Exact dense reduced-Hessian check on the critical cone for small/medium PSD problems.
    #[allow(clippy::too_many_arguments)]
    fn dense_reduced_check(
        &self,
        graph: &mut Program,
        dual: &RecoveredDuals,
        grad: &[f64],
        denom: &[f64],
        grad_ulp: &[f64],
        t: &TangentSpace,
        h: &[f64],
        curv_scale: f64,
    ) -> bool {
        if !opengams_native::dense::available() {
            return false;
        }
        let n = self.p.cols.len();
        let unpinned: Vec<usize> = (0..n)
            .filter(|&j| !self.is_elim(j) && dual.z_lo[j] == 0. && dual.z_up[j] == 0.)
            .collect();
        let nu = unpinned.len();
        if nu == 0 {
            return true;
        }
        let mut upos = vec![None; n];
        for (k, &j) in unpinned.iter().enumerate() {
            upos[j] = Some(k);
        }
        let phys: Vec<f64> = (0..n)
            .map(|j| self.x[j].abs().max(self.row_scale[j]).max(1e-24))
            .collect();
        let act_rows: Vec<usize> = (0..self.constrained.len())
            .filter(|&ci| {
                !self.is_obj_row(ci)
                    && (self.constrained[ci].1.sense == "e" || dual.lambda[ci] != 0.)
                    && t.norms[ci] > 0.
            })
            .collect();
        let me = act_rows.len();
        // Compute null space of active constraints using power-of-2 Ruiz-equilibrated A
        // so tiny/huge variable units cannot drop numerical rank in SVD.
        let mut dc: Vec<f64> = unpinned.iter().map(|&j| phys[j]).collect();
        let (dim, basis_x) = if me == 0 {
            let mut z = vec![0.; nu * nu];
            for k in 0..nu {
                z[k * nu + k] = dc[k];
            }
            (nu, z)
        } else {
            let mut a = vec![0.; me * nu];
            for (r, &ci) in act_rows.iter().enumerate() {
                for (&[i, j], &g) in self.jac_pat.iter().zip(&self.jac) {
                    if i as usize == ci
                        && let Some(k) = upos[j as usize]
                    {
                        a[r * nu + k] = g * dc[k];
                    }
                }
            }
            for _ in 0..8 {
                for r in 0..me {
                    let rn = a[r * nu..(r + 1) * nu]
                        .iter()
                        .map(|v| v.abs())
                        .fold(0.0f64, f64::max);
                    if rn > 0. && rn.is_finite() {
                        let inv = (-rn.log2().round()).exp2();
                        for v in &mut a[r * nu..(r + 1) * nu] {
                            *v *= inv;
                        }
                    }
                }
                for k in 0..nu {
                    let cn = (0..me).map(|r| a[r * nu + k].abs()).fold(0.0f64, f64::max);
                    if cn > 0. && cn.is_finite() {
                        let inv = (-cn.log2().round()).exp2();
                        for r in 0..me {
                            a[r * nu + k] *= inv;
                        }
                        dc[k] *= inv;
                    }
                }
            }
            let Ok(svd) = opengams_native::dense::right_singular(a, me, nu) else {
                return false;
            };
            let cutoff = (f64::EPSILON * me.max(nu) as f64).sqrt() * svd.values[0];
            let rank = svd.values.iter().filter(|&&s| s > cutoff).count();
            if rank >= nu {
                return true;
            }
            let dim = nu - rank;
            let mut z = vec![0.; dim * nu];
            for i in 0..dim {
                let u = &svd.vectors[(rank + i) * nu..(rank + i + 1) * nu];
                let mut rel_max = 0.0f64;
                for k in 0..nu {
                    let val = dc[k] * u[k];
                    z[i * nu + k] = val;
                    rel_max = rel_max.max(val.abs() / phys[unpinned[k]]);
                }
                if rel_max > 0. && rel_max.is_finite() {
                    for k in 0..nu {
                        z[i * nu + k] /= rel_max;
                    }
                }
            }
            (dim, z)
        };
        // Form exact reduced Hessian R = Z^T H Z in physical null-space coordinates,
        // then apply Sylvester diagonal congruence D R D so wide curvature scales
        // stay well-conditioned without changing inertia.
        let mut h_un = vec![0.; nu * nu];
        for (&[i, j], &v) in self.hess_pat.iter().zip(h) {
            if let (Some(a), Some(b)) = (upos[i as usize], upos[j as usize]) {
                h_un[a * nu + b] = v;
                h_un[b * nu + a] = v;
            }
        }
        let mut raw = vec![0.; dim * dim];
        let mut diag_abs = vec![0.; dim];
        let mut tmp = vec![0.; nu];
        for i in 0..dim {
            let u = &basis_x[i * nu..(i + 1) * nu];
            let mut abs_sum = 0.0f64;
            for r in 0..nu {
                tmp[r] = (0..nu).map(|c| h_un[r * nu + c] * u[c]).sum();
                let ur = u[r].abs();
                if ur != 0. {
                    abs_sum += ur
                        * (0..nu)
                            .map(|c| (h_un[r * nu + c] * u[c]).abs())
                            .sum::<f64>();
                }
            }
            diag_abs[i] = abs_sum;
            for j in 0..=i {
                let v = &basis_x[j * nu..(j + 1) * nu];
                let val: f64 = tmp.iter().zip(v).map(|(x, y)| x * y).sum();
                raw[i * dim + j] = val;
                raw[j * dim + i] = val;
            }
        }
        // Check every diagonal against its own cancellation bound sum_{r,c} |u_r H_{rc} u_c|
        // (never against an unrelated coordinate's global max) and build a 2-pass Sylvester
        // congruence that keeps small-scale negative modes at O(1).
        let diag_neg_tol = (64. * f64::EPSILON * (nu as f64).max(1.)).min(1e-10);
        let mut d_con = vec![0.0f64; dim];
        for i in 0..dim {
            let diag = raw[i * dim + i];
            let bound = diag_neg_tol * diag_abs[i];
            if !diag.is_finite() || diag < -bound {
                return false;
            }
            if diag > bound {
                d_con[i] = 1.0 / diag.sqrt();
            }
        }
        for i in 0..dim {
            if d_con[i] == 0. {
                let mut m_pos = 0.0f64;
                let mut m_zero = 0.0f64;
                for j in 0..dim {
                    if j == i {
                        continue;
                    }
                    let a = raw[i * dim + j].abs();
                    if d_con[j] > 0. {
                        m_pos = m_pos.max(a * d_con[j]);
                    } else {
                        m_zero = m_zero.max(a);
                    }
                }
                let denom_i = m_pos.max(m_zero.sqrt());
                d_con[i] = if denom_i > 0. && denom_i.is_finite() {
                    (1.0 / denom_i).min(1e150)
                } else {
                    1.0
                };
            }
        }
        if d_con.iter().any(|v| !v.is_finite() || *v <= 0.) {
            return false;
        }
        let mut red = vec![0.; dim * dim];
        for i in 0..dim {
            for j in 0..=i {
                let val = d_con[i] * raw[i * dim + j] * d_con[j];
                red[i * dim + j] = val;
                red[j * dim + i] = val;
            }
        }
        let red_norm = red
            .chunks(dim)
            .map(|r| r.iter().map(|v| v.abs()).sum::<f64>())
            .fold(0.0f64, f64::max);
        let neg_tol = (64. * f64::EPSILON * (dim as f64).max(1.) * red_norm.max(1.)).min(1e-10);
        let floor_d = (2. * TOL).max(f64::EPSILON * dim as f64 * red_norm);
        let Ok(eig) = opengams_native::dense::symmetric(red, dim) else {
            return false;
        };
        if eig.values[0] < -neg_tol {
            return false;
        }
        let mut pos_modes = Vec::new();
        let mut flat_modes = Vec::new();
        let mut dx = vec![0.; n];
        let mut dec = 0.0f64;
        for (&lam, weights) in eig.values.iter().zip(eig.vectors.chunks(dim)) {
            let mut v = vec![0.; n];
            for ((&w, &dc_i), row) in weights.iter().zip(&d_con).zip(basis_x.chunks(nu)) {
                let coef = w * dc_i;
                for (&j, &a) in unpinned.iter().zip(row) {
                    v[j] += coef * a;
                }
            }
            let gv: f64 = v.iter().zip(grad).map(|(a, b)| a * b).sum();
            if lam > floor_d {
                // In Sylvester coordinates, v^T H v == lam directly.
                dec += 0.5 * gv * gv / lam;
                let step = -gv / lam;
                for j in 0..n {
                    dx[j] += step * v[j];
                }
                pos_modes.push(v);
            } else {
                let rel_max = unpinned
                    .iter()
                    .map(|&j| v[j].abs() / phys[j])
                    .fold(0.0f64, f64::max);
                let mut gv_n = gv;
                if rel_max > 0. && rel_max.is_finite() {
                    for xj in &mut v {
                        *xj /= rel_max;
                    }
                    gv_n /= rel_max;
                }
                let dv: f64 = v.iter().zip(denom).map(|(a, b)| a.abs() * b).sum();
                let gv_ulp: f64 = v.iter().zip(grad_ulp).map(|(a, b)| a.abs() * b).sum();
                if gv_n.abs() > DUAL_REL_TOL * dv && gv_n.abs() > gv_ulp {
                    return false;
                }
                flat_modes.push((v, gv_n));
            }
        }
        if !dec.is_finite() || dec > TOL * curv_scale || flat_modes.len() > MAX_FLAT_DENSE {
            return false;
        }
        let max_s = t.scale.iter().copied().fold(0.0f64, f64::max);
        for &j in &unpinned {
            let d = dx[j];
            let xn = self.x[j] + d;
            if d == 0.
                || (self.x[j].abs() <= 1e-18 * max_s.max(1e-12)
                    && d.abs() <= 1e-18 * max_s.max(1e-12))
                || (xn.abs() <= 1e-2 * d.abs()
                    && dec <= 1e-10 * curv_scale
                    && d.abs() <= 1e-6 * max_s.max(self.row_scale[j]))
            {
                continue;
            }
            let ds = self.x[j].abs().max(xn.abs()).max(self.row_scale[j]);
            if ds == 0. || d.abs() > STEP_REL_TOL * ds {
                return false;
            }
        }
        let quad_form = |hm: &[f64], v: &[f64]| -> f64 {
            self.hess_pat
                .iter()
                .zip(hm)
                .map(|(&[i, j], &val)| {
                    val * v[i as usize] * v[j as usize] * if i == j { 1. } else { 2. }
                })
                .sum()
        };
        let quad_abs = |hm: &[f64], v: &[f64]| -> f64 {
            self.hess_pat
                .iter()
                .zip(hm)
                .map(|(&[i, j], &val)| {
                    (val * v[i as usize] * v[j as usize]).abs() * if i == j { 1. } else { 2. }
                })
                .sum()
        };
        if !pos_modes.is_empty() && dx.iter().any(|&d| d != 0.) {
            let mut y4: Vec<f64> = (0..n)
                .map(|j| (self.x[j] + 4. * dx[j]).clamp(self.p.cols[j].lo, self.p.cols[j].up))
                .collect();
            let mut h4 = self.hessian_at(graph, &y4, &dual.lambda);
            for _ in 0..3 {
                if h4.is_some() {
                    break;
                }
                for (yj, &xj) in y4.iter_mut().zip(self.x) {
                    *yj = 0.5 * (xj + *yj);
                }
                h4 = self.hessian_at(graph, &y4, &dual.lambda);
            }
            let Some(h4) = h4 else { return false };
            if pos_modes.iter().any(|v| quad_form(&h4, v) <= 0.) {
                return false;
            }
        }
        // Verify flat/weak modes do not descend or turn concave nearby.
        if !flat_modes.is_empty() {
            let Some((base_l, base_peak)) = self.eval_lagrangian(graph, self.x, &dual.lambda)
            else {
                return false;
            };
            let eps_l = 16. * f64::EPSILON * base_peak.max(curv_scale);
            enum Side {
                Out,
                Undef,
                Ok(f64, f64, bool),
            }
            let eval_side = |g: &mut Program, dir: &[f64], step_t: f64| -> Side {
                let mut y = self.x.to_vec();
                let mut moved = false;
                for j in 0..n {
                    if dir[j] != 0. {
                        let target = self.x[j] + step_t * dir[j];
                        if target < self.p.cols[j].lo || target > self.p.cols[j].up {
                            return Side::Out;
                        }
                        y[j] = target;
                        moved |= y[j] != self.x[j];
                    }
                }
                if !moved {
                    return Side::Out;
                }
                let Some((val, pk)) = self.eval_lagrangian(g, &y, &dual.lambda) else {
                    return Side::Undef;
                };
                let Some(hy) = self.hessian_at(g, &y, &dual.lambda) else {
                    return Side::Undef;
                };
                let curv_ref = quad_abs(&hy, dir).max(quad_abs(h, dir));
                let curv_ok = quad_form(&hy, dir) >= -floor_d * curv_ref;
                Side::Ok(val, pk, curv_ok)
            };
            let check_pair = |g: &mut Program, dir: &[f64], gv: f64, step_t: f64| -> bool {
                let p = eval_side(g, dir, step_t);
                let m = eval_side(g, dir, -step_t);
                let lin_pad = step_t * gv.abs();
                for s in [&p, &m] {
                    match *s {
                        Side::Undef => return false,
                        Side::Ok(v, pk, ok)
                            if !ok || v < base_l - lin_pad - eps_l.max(16. * f64::EPSILON * pk) =>
                        {
                            return false;
                        }
                        _ => {}
                    }
                }
                if let (Side::Ok(vp, pkp, _), Side::Ok(vm, pkm, _)) = (p, m) {
                    let eps_2 = 32. * f64::EPSILON * base_peak.max(pkp).max(pkm).max(curv_scale);
                    if (vp - base_l) + (vm - base_l) < -eps_2 {
                        return false;
                    }
                }
                true
            };
            for (v, gv) in &flat_modes {
                for step_t in [1e-4, 1e-3] {
                    if !check_pair(graph, v, *gv, step_t) {
                        return false;
                    }
                }
            }
            for a in 0..flat_modes.len() {
                for b in a + 1..flat_modes.len() {
                    for s in [1., -1.] {
                        let comb: Vec<f64> = flat_modes[a]
                            .0
                            .iter()
                            .zip(&flat_modes[b].0)
                            .map(|(x, y)| x + s * y)
                            .collect();
                        let gv = flat_modes[a].1 + s * flat_modes[b].1;
                        if !check_pair(graph, &comb, gv, 1e-3) {
                            return false;
                        }
                    }
                }
            }
        }
        true
    }

    /// `Some` if a better point lies beside one that the curvature checks confirmed.
    ///
    /// They hold a limit in place by any price, also by one that is only rounding. Here a
    /// price far below the largest one holds nothing. The curvature is least along an
    /// eigenvector with some of these limits held, so sets of them are searched. That only
    /// finds directions: the objective itself decides, in exact arithmetic on the rows as
    /// written. All work is limited, and a search that ends early gives nothing.
    fn falls_beside(
        &self,
        graph: &mut Program,
        dual: &RecoveredDuals,
        denom: &[f64],
        late: &impl Fn(usize) -> bool,
    ) -> Option<()> {
        use opengams_native::dense::{PseudoInverse as Inverse, right_singular, symmetric};
        let cols: Vec<usize> = (0..self.x.len()).filter(|&j| !self.is_elim(j)).collect();
        let (k, m) = (cols.len(), self.constrained.len());
        let done = Cell::new(0usize);
        let spend = |work: usize| {
            done.set(done.get().saturating_add(work));
            #[cfg(test)]
            tests::BESIDE_DONE.set(done.get());
            (done.get() <= BESIDE_WORK && !late(0)).then_some(())
        };
        spend(k.saturating_mul(10 * k * k + 10 * m))?;
        let h = self.hessian_at(graph, self.x, &dual.lambda)?;
        let along = |a: &[f64], b: &[f64]| a.iter().zip(b).map(|(x, y)| x * y).sum::<f64>();
        let size = |a: &[f64]| a.iter().fold(0f64, |a, v| a.max(v.abs()));
        // From here on a column counts in units of its level, or of 1 near zero.
        let unit = cols.iter().map(|&j| self.x[j].abs());
        let unit: Vec<f64> = unit.map(|v| if v < TOL { 1. } else { v }).collect();
        let mut pos = vec![None; self.x.len()];
        cols.iter().enumerate().for_each(|(c, &j)| pos[j] = Some(c));
        // The curvature, and the size of the terms that cancel in the slope of a column.
        let mut curve = vec![0.; k * k];
        let mut terms: Vec<f64> = (0..k).map(|c| denom[cols[c]] * unit[c]).collect();
        for (&[i, j], &v) in self.hess_pat.iter().zip(&h) {
            if let (Some(a), Some(b)) = (pos[i as usize], pos[j as usize]) {
                let v = v * unit[a] * unit[b];
                (curve[a * k + b], curve[b * k + a]) = (v, v);
                terms[a] += (v * self.x[j as usize] / unit[b]).abs();
                terms[b] += (v * self.x[i as usize] / unit[a]).abs();
            }
        }
        // The limits met here: the way out, the row with its unit, and if a price holds it.
        let (bend, small) = (size(&curve), 1e-9 * size(&terms));
        let (mut limits, mut sides) = (Vec::new(), vec![vec![0.; k]; m]);
        for (&[i, j], &g) in self.jac_pat.iter().zip(&self.jac) {
            if let Some(c) = pos[j as usize] {
                sides[i as usize][c] = g * unit[c];
            }
        }
        for (i, mut side) in sides.into_iter().enumerate() {
            let (sense, most) = (self.constrained[i].1.sense, size(&side));
            let out = if sense == "g" { -1. } else { 1. } / most;
            let held = sense == "e" || dual.lambda[i].abs() * most > small;
            if !self.is_obj_row(i) && most > 0. && (held || -out * self.values[i] <= TOL) {
                side.iter_mut().for_each(|v| *v *= out);
                limits.push((side, Some((i, out)), held));
            }
        }
        for (c, &j) in cols.iter().enumerate() {
            let v = &self.p.cols[j];
            let (low, high) = (self.x[j] - v.lo, v.up - self.x[j]);
            for (gap, z, out) in [(low, dual.z_lo[j], -1.), (high, dual.z_up[j], 1.)] {
                let held = z * unit[c] > small;
                if held || gap <= TOL * unit[c] {
                    let side = (0..k).map(|b| if b == c { out } else { 0. });
                    limits.push((side.collect(), None, held));
                }
            }
        }
        // Whether the objective falls about as the curvature tells, `t` along `way`, with no
        // limit missed by more than now. The rounding of the step counts at the row's price.
        let falls_along =
            |way: &[f64], t: f64, fall: f64, rows: &[Option<(usize, f64)>], back: &Inverse| {
                let mut d = vec![0.; self.x.len()];
                (0..k).for_each(|c| d[cols[c]] = t * way[c] * unit[c]);
                // What a row changes by, or its value at the end of the step.
                let row = |i: usize, d: &[f64], change: bool| {
                    let r = self.constrained[i].1;
                    spend(400 * r.expression.len())?;
                    let mut steps = steps_at(self.p, r, d)?;
                    if change {
                        steps.extend(r.expression.iter().copied());
                        steps.push(Step::Binary(Op::Sub));
                    }
                    enclosure::directed(&steps, self.x)
                };
                // Follow the held rows, which may bend. A column at its bound stays there.
                for _ in 0..8 {
                    let mut miss = vec![0.; rows.len() + 1];
                    for (miss, r) in miss[1..].iter_mut().zip(rows) {
                        if let Some((i, out)) = *r {
                            *miss = -out * row(i, &d, true)?.iter().sum::<f64>() / 2.;
                        }
                    }
                    for (c, more) in back.apply(&miss).into_iter().enumerate() {
                        let (x, v) = (self.x[cols[c]], &self.p.cols[cols[c]]);
                        if way[c] != 0. || (x != v.lo && x != v.up) {
                            d[cols[c]] += more * unit[c];
                        }
                    }
                }
                if !(0..k).all(|c| {
                    let (v, x, d) = (&self.p.cols[cols[c]], self.x[cols[c]], d[cols[c]]);
                    let kept = d == 0. || if d < 0. { d > v.lo - x } else { d < v.up - x };
                    kept && d.abs() <= 2. * t * unit[c]
                }) {
                    return Some(false);
                }
                let mut room = vec![None; m];
                for (&[i, j], &g) in self.jac_pat.iter().zip(&self.jac) {
                    let term = 16. * f64::EPSILON * (g * d[j as usize]).abs();
                    if d[j as usize] != 0. {
                        *room[i as usize].get_or_insert(0.) += term;
                    }
                }
                // The objective is a column of its own, or what its row leaves for it.
                let (mut low, mut high) = (self.sign * d[0], self.sign * d[0]);
                for (i, room) in (0..m).filter_map(|i| Some((i, room[i]?))) {
                    let ([lo, hi], price) = (row(i, &d, true)?, dual.lambda[i]);
                    if self.is_obj_row(i) {
                        low += (price * lo).min(price * hi);
                        high += (price * lo).max(price * hi);
                        continue;
                    }
                    let held = rows.iter().flatten().any(|r| r.0 == i);
                    let over = |[lo, hi]: [f64; 2]| match self.constrained[i].1.sense {
                        "l" if !held => hi,
                        "g" if !held => -lo,
                        _ => hi.max(-lo),
                    };
                    let worse = over([lo, hi]).max(0.);
                    if worse > room && (held || over(row(i, &d, false)?) > 0.) {
                        return Some(false);
                    }
                    high += price.abs() * worse;
                }
                let gain = 0.5 * fall * t * t;
                Some(high <= 0.25 * gain && low >= 4. * gain)
            };
        // Each set of limits to hold grows by loose ones after its last one.
        let held: Vec<_> = (0..limits.len()).filter(|&i| limits[i].2).collect();
        let (mut sets, mut at) = (vec![(held, 0)], 0);
        while at < sets.len() {
            let (set, next) = std::mem::take(&mut sets[at]);
            at += 1;
            let tall = set.len() + 1;
            let cost = 10_000 + 100 * limits.len() + 10 * tall * k * tall.max(k);
            spend(cost)?;
            let mut matrix = vec![0.; k];
            matrix.extend(set.iter().flat_map(|&i| &limits[i].0));
            let svd = right_singular(matrix.clone(), tall, k).ok()?;
            let rank = svd.values.iter().filter(|&&s| s > 1e-9 * svd.values[0]);
            let free: Vec<&[f64]> = svd.vectors.chunks(k).skip(rank.count()).collect();
            if free.is_empty() {
                continue;
            }
            let mut reduced = Vec::new();
            for u in &free {
                let bent: Vec<f64> = curve.chunks(k).map(|h| along(h, u)).collect();
                reduced.extend(free.iter().map(|u| along(&bent, u)));
            }
            let eig = symmetric(reduced, free.len()).ok()?;
            let falls = eig.values.iter().filter(|&&v| v < -1e-9 * bend).count();
            for (i, side) in (0..falls).flat_map(|i| [(i, 1.), (i, -1.)]) {
                let w = &eig.vectors[i * free.len()..];
                let part = |c: usize| w.iter().zip(&free).map(|(w, u)| w * u[c]).sum::<f64>();
                let clean = |v: f64| if v.abs() > 1e-12 { side * v } else { 0. };
                let d: Vec<f64> = (0..k).map(|c| clean(part(c))).collect();
                // Shorter steps than `first` drown in the rounding of the slopes.
                let round: f64 = d.iter().zip(&terms).map(|(d, t)| (d * t).abs()).sum();
                let first = (8. * f64::EPSILON * round / -eig.values[i]).max(1e-9);
                if first > NEAR || limits.iter().any(|l| !l.2 && along(&l.0, &d) > 1e-9) {
                    continue;
                }
                spend(cost)?;
                let back = Inverse::new(matrix.clone(), tall, k, 1e-9).ok()?;
                let rows: Vec<_> = set.iter().map(|&i| limits[i].1).collect();
                let mut steps = [NEAR, (first * NEAR).sqrt(), first].into_iter();
                let along = |t| falls_along(&d, t, eig.values[i], &rows, &back);
                if steps.try_fold(true, |all, t| Some(all && along(t)?))? {
                    return Some(());
                }
            }
            if falls > 0 {
                let more = (next..limits.len()).filter(|&i| !limits[i].2);
                sets.extend(more.map(|i| ([&set[..], &[i]].concat(), i + 1)));
            }
        }
        None
    }

    #[allow(clippy::too_many_arguments)]
    fn check_flat_higher_order(
        &self,
        graph: &mut Program,
        dual: &RecoveredDuals,
        t: &TangentSpace,
        sums: &[f64],
        floor: f64,
        reg_psd: bool,
        late: &impl Fn(usize) -> bool,
        budget_reason: &Cell<Option<&'static str>>,
    ) -> Result<Option<&'static str>, RejectReason> {
        let n = self.p.cols.len();
        if n > DENSE_FLAT_LIMIT && reg_psd {
            return Ok(Some("more than 2,000 variables"));
        }
        let flat_cols = |j: usize| {
            t.columns[j].is_some_and(|k| !t.linear[k] && (t.weak[k] || sums[k] <= 4. * floor))
        };
        if (0..n).any(flat_cols) {
            let soft_floor = (2. * SOFT).min(floor);
            if [1., -1.].into_iter().all(|side| {
                let ys = self.aside_point(t, side, flat_cols);
                self.hessian_at(graph, &ys, &dual.lambda)
                    .is_some_and(|hs| self.factor_definite(t, &hs, soft_floor, late).is_some())
            }) {
                return Ok(None);
            }
            if let Some(why) = budget_reason.get() {
                return Ok(Some(why));
            }
            let flat_list: Vec<usize> = (0..n).filter(|&j| flat_cols(j)).collect();
            let mut is_flat = vec![false; n];
            for &j in &flat_list {
                is_flat[j] = true;
            }
            let nl_touches = self.jac_pat.iter().zip(&self.jac).any(|(&[i, j], &g)| {
                let (ci, j) = (i as usize, j as usize);
                g != 0.
                    && !self.is_obj_row(ci)
                    && t.rows[ci].is_some()
                    && self.constrained[ci].1.affine.is_none()
                    && is_flat[j]
            });
            if !nl_touches && flat_list.len() <= 64 {
                let mut entries: Vec<(usize, usize, f64)> =
                    (0..t.free).map(|k| (k, k, 1.0)).collect();
                for pos in &t.rows {
                    if let Some(r) = *pos {
                        entries.push((r, r, -LSQ_REG));
                    }
                }
                for (&[i, j], &g) in self.jac_pat.iter().zip(&self.jac) {
                    let ci = i as usize;
                    if g != 0.
                        && let Some(r) = t.rows[ci]
                        && let Some(k) = t.columns[j as usize]
                        && t.norms[ci] > 0.
                    {
                        entries.push((r, k, g * t.scale[j as usize] / t.norms[ci]));
                    }
                }
                if let (Some((base_l, _)), Some(pf)) = (
                    self.eval_lagrangian(graph, self.x, &dual.lambda),
                    inertia::factor(t.diagonal.len(), entries.into_iter(), late),
                ) {
                    let probe = |g: &mut Program, raw: &[(usize, f64)]| -> Option<bool> {
                        let mut rhs = vec![0.; t.diagonal.len()];
                        for &(j, v) in raw {
                            if let Some(k) = t.columns[j] {
                                rhs[k] = v;
                            }
                        }
                        let sol = pf.solve(rhs);
                        let mut y = self.x.to_vec();
                        let mut moved = false;
                        for (j, pos) in t.columns.iter().enumerate() {
                            if let Some(k) = *pos {
                                let d = sol[k] * t.scale[j];
                                if d != 0. {
                                    let target = self.x[j] + d;
                                    if target < self.p.cols[j].lo || target > self.p.cols[j].up {
                                        return None;
                                    }
                                    y[j] = target;
                                    moved = true;
                                }
                            }
                        }
                        moved.then(|| {
                            self.eval_lagrangian(g, &y, &dual.lambda)
                                .is_some_and(|(v, _)| v > base_l)
                        })
                    };
                    let (mut all_up, mut saw_rise) = (true, false);
                    for &j in &flat_list {
                        for side in [1e-3, -1e-3] {
                            if let Some(ok) = probe(graph, &[(j, side)]) {
                                saw_rise |= ok;
                                all_up &= ok;
                            }
                        }
                    }
                    if all_up {
                        for &[i, j] in &self.hess_pat {
                            let (a, b) = (i as usize, j as usize);
                            if a != b && is_flat[a] && is_flat[b] {
                                for (sa, sb) in
                                    [(1e-3, 1e-3), (1e-3, -1e-3), (-1e-3, 1e-3), (-1e-3, -1e-3)]
                                {
                                    if let Some(ok) = probe(graph, &[(a, sa), (b, sb)]) {
                                        saw_rise |= ok;
                                        all_up &= ok;
                                    }
                                }
                            }
                        }
                    }
                    if all_up && saw_rise {
                        return Ok(None);
                    }
                } else if let Some(why) = budget_reason.get() {
                    return Ok(Some(why));
                }
            }
        }
        Err(RejectReason::FlatUnchecked(
            "indeterminate or flat nonconvex curvature without existence proof".into(),
        ))
    }
    /// If the objective row has 1..=3 active `min`/`max`/`abs` ties (`a(x) == b(x)`) proven
    /// via directed MPFR enclosures and no non-tied near-kink touching the verification box,
    /// expand all `2^k` smooth branch problems for joint certification.
    fn objective_kink_branches(&self, row_idx: usize) -> Option<Vec<Problem>> {
        let r = &self.p.rows[row_idx];
        if r.affine.is_some()
            || r.folded
                .iter()
                .any(|s| matches!(s, Step::SmoothMin(_)) || s.discontinuous())
        {
            return None;
        }
        let mut pt_abs = Vec::new();
        let mut pt_ext = Vec::new();
        enclosure::original_with(&r.folded, self.x, |step, args| {
            match step {
                Step::Function("abs") => pt_abs.push(args.first().and_then(Range::ends)?),
                Step::Extremum(_) => pt_ext.push((
                    args.first().and_then(Range::ends)?,
                    args.get(1).and_then(Range::ends)?,
                )),
                _ => {}
            }
            Some(None)
        })?;
        let mut bx_abs = Vec::new();
        let mut bx_ext = Vec::new();
        enclosure::original_with(&r.folded, self.x, |step, args| {
            match step {
                Step::Column(j) if !self.fixed[j] => {
                    let rad = 1e-6
                        * if self.phys_scale[j] > 0. {
                            self.phys_scale[j]
                        } else {
                            1e-3
                        };
                    let v = &self.p.cols[j];
                    let lo = (self.x[j] - rad).max(v.lo);
                    let hi = (self.x[j] + rad).min(v.up);
                    return Some(Some(Range::number(lo)?.hull(Range::number(hi)?)));
                }
                Step::Function("abs") => bx_abs.push(args.first().and_then(Range::ends)?),
                Step::Extremum(_) => bx_ext.push((
                    args.first().and_then(Range::ends)?,
                    args.get(1).and_then(Range::ends)?,
                )),
                _ => {}
            }
            Some(None)
        })?;

        let mut abs_i = 0usize;
        let mut ext_i = 0usize;
        let mut stack: Vec<Vec<Vec<Step>>> = Vec::new();
        let mut splits = 0usize;
        for &step in &r.folded {
            match step {
                Step::Number(_) | Step::Column(_) | Step::Absent(_) => {
                    stack.push(vec![vec![step]]);
                }
                Step::Function("abs") => {
                    let ts = stack.pop()?;
                    let [pa, pb] = *pt_abs.get(abs_i)?;
                    let [ba, bb] = *bx_abs.get(abs_i)?;
                    abs_i += 1;
                    if bb < 0. {
                        let mut out = ts;
                        for t in &mut out {
                            t.push(Step::Neg);
                        }
                        stack.push(out);
                    } else if ba > 0. {
                        stack.push(ts);
                    } else if pa <= 0. && pb >= 0. {
                        splits += 1;
                        if splits > 3 || ts.len() * 2 > 8 {
                            return None;
                        }
                        let mut both = Vec::with_capacity(ts.len() * 2);
                        for t in ts {
                            let mut neg = t.clone();
                            neg.push(Step::Neg);
                            both.push(t);
                            both.push(neg);
                        }
                        stack.push(both);
                    } else {
                        // Non-tied abs kink lies inside the verification enclosure.
                        return None;
                    }
                }
                Step::Extremum(is_min) => {
                    let bts = stack.pop()?;
                    let ats = stack.pop()?;
                    let ([pa1, pb1], [pa2, pb2]) = *pt_ext.get(ext_i)?;
                    let ([ba1, bb1], [ba2, bb2]) = *bx_ext.get(ext_i)?;
                    ext_i += 1;
                    if bb1 < ba2 {
                        stack.push(if is_min { ats } else { bts });
                    } else if bb2 < ba1 {
                        stack.push(if is_min { bts } else { ats });
                    } else if !(pb1 < pa2 || pb2 < pa1) {
                        splits += 1;
                        if splits > 3 || ats.len() + bts.len() > 8 {
                            return None;
                        }
                        let mut both = ats;
                        both.extend(bts);
                        stack.push(both);
                    } else {
                        // Non-tied min/max kink lies inside the verification enclosure.
                        return None;
                    }
                }
                Step::Neg | Step::Function(_) => {
                    let mut ts = stack.pop()?;
                    for t in &mut ts {
                        t.push(step);
                    }
                    stack.push(ts);
                }
                Step::Binary(_) => {
                    let bts = stack.pop()?;
                    let ats = stack.pop()?;
                    if ats.len() * bts.len() > 8 {
                        return None;
                    }
                    let mut combined = Vec::with_capacity(ats.len() * bts.len());
                    for a in &ats {
                        for b in &bts {
                            let mut t = Vec::with_capacity(a.len() + b.len() + 1);
                            t.extend_from_slice(a);
                            t.extend_from_slice(b);
                            t.push(step);
                            combined.push(t);
                        }
                    }
                    stack.push(combined);
                }
                Step::SmoothMin(_) => return None,
            }
        }
        if splits == 0 || stack.len() != 1 {
            return None;
        }
        let tapes = stack.pop()?;
        if tapes.len() <= 1 || tapes.len() > 8 {
            return None;
        }
        Some(
            tapes
                .into_iter()
                .map(|folded| {
                    let mut clone = self.p.clone();
                    clone.rows[row_idx].folded = folded;
                    clone
                })
                .collect(),
        )
    }
}

fn bound_weight(price: f64, slack: f64, max_w: f64) -> f64 {
    if price > 0. && slack <= NEAR {
        (price / NEAR).min(max_w)
    } else {
        0.
    }
}

fn add_additive_term_slopes(r: &Row, x: &[f64], weight: f64, denom: &mut [f64]) {
    let mut slices: Vec<&[Step]> = vec![&r.folded];
    let mut leaves: Vec<&[Step]> = Vec::new();
    while let Some(ops) = slices.pop() {
        match ops.last() {
            Some(Step::Binary(Op::Add | Op::Sub)) => {
                let body = &ops[..ops.len() - 1];
                if let Some(right) = crate::algebra::suffix(body) {
                    slices.push(&body[..body.len() - right.len()]);
                    slices.push(right);
                } else {
                    leaves.push(ops);
                }
            }
            Some(Step::Neg) => slices.push(&ops[..ops.len() - 1]),
            _ => leaves.push(ops),
        }
    }
    if leaves.len() <= 1 {
        return;
    }
    let mut term_sum = vec![0.0f64; denom.len()];
    for leaf in leaves {
        if crate::proof::defined_affine(leaf) {
            continue;
        }
        if let Ok((_, g)) = crate::algebra::activity::gradient(leaf, x, r.line) {
            for (j, dv) in g {
                if dv.is_finite() {
                    term_sum[j] += weight * dv.abs();
                }
            }
        }
    }
    for (d, s) in denom.iter_mut().zip(term_sum) {
        *d = d.max(s);
    }
}

fn has_nonsmooth_op(ops: &[Step]) -> bool {
    ops.iter().any(|&s| {
        matches!(
            s,
            Step::Function("abs") | Step::Extremum(_) | Step::SmoothMin(_)
        ) || s.discontinuous()
    })
}

fn is_proven_convex(p: &Problem, graph: &mut Program, x: &[f64], lambda: &[f64]) -> bool {
    if graph.convex_curvature(x, lambda).is_some() {
        return true;
    }
    let dummy = Candidate {
        status: 0,
        primal: x.to_vec(),
        lower_dual: vec![0.; x.len()],
        upper_dual: vec![0.; x.len()],
        multipliers: lambda.to_vec(),
        iterations: 0,
        regularization: 0.,
    };
    shape::convex(p, &dummy)
}

/// Whether the problem is convex in every row that takes part, proven by rules on the
/// expression or by an exact sum of squares. Then the prices bound the objective
/// everywhere, whatever their size, and no price has to hold a direction that falls.
///
/// An inequality has to bend its own way. An equation has to bend the way of its price:
/// it defines the objective, or a value that only matters in one direction. One without
/// a price defines a value that is only reported. It is left out of the bound.
fn proven_convex(p: &Problem, prices: &[f64], late: &impl Fn(usize) -> bool) -> bool {
    let rows = p.rows.iter().filter(|r| r.sense != "n");
    rows.zip(prices).all(|(r, &price)| {
        let up = match r.sense {
            _ if r.affine.is_some() => return true,
            "l" => true,
            "g" => false,
            "e" if price == 0. => return true,
            "e" => price > 0.,
            _ => return false,
        };
        shape::bends(p, r, up) || crate::proof::curvature::bends(p, r, up, || late(0))
    })
}

/// Structurally prove `lam * (r(x) - coef * z) >= 0` as a sum of squares so `z == 0` is global.
fn is_sum_of_squares_objective(r: &Row, lam: f64) -> bool {
    if r.affine.is_some() || r.rhs != 0. {
        return false;
    }
    #[derive(Clone, Copy, PartialEq, Eq)]
    enum Sign {
        Zero,
        NonNeg,
        NonPos,
        Unknown,
    }
    let mut stack = Vec::new();
    for &step in &r.folded {
        let res = match step {
            Step::Number(0.) => Sign::Zero,
            Step::Number(v) if v > 0. => Sign::NonNeg,
            Step::Number(_) => Sign::NonPos,
            Step::Column(0) => Sign::Zero,
            Step::Column(_) | Step::Absent(_) => Sign::Unknown,
            Step::Neg => match stack.pop() {
                Some(Sign::Zero) => Sign::Zero,
                Some(Sign::NonNeg) => Sign::NonPos,
                Some(Sign::NonPos) => Sign::NonNeg,
                _ => Sign::Unknown,
            },
            Step::Function("sqr") => {
                let _ = stack.pop();
                Sign::NonNeg
            }
            Step::Function(_) => {
                let _ = stack.pop();
                Sign::Unknown
            }
            Step::Binary(op) => {
                let (Some(b), Some(a)) = (stack.pop(), stack.pop()) else {
                    return false;
                };
                match (op, a, b) {
                    (Op::Add, Sign::Zero, s)
                    | (Op::Add, s, Sign::Zero)
                    | (Op::Sub, s, Sign::Zero) => s,
                    (Op::Add, Sign::NonNeg, Sign::NonNeg)
                    | (Op::Sub, Sign::NonNeg, Sign::NonPos)
                    | (Op::Sub, Sign::Zero, Sign::NonPos) => Sign::NonNeg,
                    (Op::Add, Sign::NonPos, Sign::NonPos)
                    | (Op::Sub, Sign::NonPos, Sign::NonNeg)
                    | (Op::Sub, Sign::Zero, Sign::NonNeg) => Sign::NonPos,
                    (Op::Mul | Op::Div, Sign::Zero, _) => Sign::Zero,
                    (Op::Mul, _, Sign::Zero) => Sign::Zero,
                    (Op::Mul | Op::Div, Sign::NonNeg, Sign::NonNeg)
                    | (Op::Mul | Op::Div, Sign::NonPos, Sign::NonPos) => Sign::NonNeg,
                    (Op::Mul | Op::Div, Sign::NonNeg, Sign::NonPos)
                    | (Op::Mul | Op::Div, Sign::NonPos, Sign::NonNeg) => Sign::NonPos,
                    _ => Sign::Unknown,
                }
            }
            Step::Extremum(_) => {
                let _ = (stack.pop(), stack.pop());
                Sign::Unknown
            }
            Step::SmoothMin(_) => {
                let _ = (stack.pop(), stack.pop(), stack.pop());
                Sign::Unknown
            }
        };
        stack.push(res);
    }
    matches!(
        stack.as_slice(),
        [Sign::Zero] | [Sign::NonNeg] if stack[0] == Sign::Zero || lam > 0.
    ) || matches!(stack.as_slice(), [Sign::NonPos] if lam < 0.)
}

#[cfg(test)]
mod tests {
    use super::*;
    thread_local!(pub(super) static BESIDE_DONE: Cell<usize> = const { Cell::new(0) });
    use crate::nonlinear::tests::generated;

    fn available() -> bool {
        opengams_native::precise::available()
    }

    #[test]
    fn rejects_asymptote_candidates_directly() {
        if !available() {
            return;
        }
        let (p, s) = generated("variable x, z; equation o; o.. z =e= exp(-(x - 1e8));");
        assert!(matches!(
            certify(&p, &s, &[(-21f64).exp(), 1e8 + 21.]),
            CertVerdict::FeasibleNonoptimal(_)
        ));
        assert!(matches!(
            certify(&p, &s, &[0.0, 100005923.19918826]),
            CertVerdict::FeasibleNonoptimal(_)
        ));
    }

    #[test]
    fn rejects_smooth_non_minimizer_directly() {
        if !available() {
            return;
        }
        let (p, s) = generated(
            "scalar a; a = power(2, -24); variables x, y, z; equations o, c;
             o.. z =e= y - x + sqr(a)*x + a*sqr(x) + power(x, 3); c.. y - x =e= 1;",
        );
        let at = |name: &str| p.cols.iter().position(|c| c.name == name).unwrap();
        let mut x = vec![0.; p.cols.len()];
        (x[at("z")], x[at("y")], x[at("x")]) = (1.0, 1.0, 0.0);
        assert!(matches!(
            certify(&p, &s, &x),
            CertVerdict::FeasibleNonoptimal(_)
        ));
    }

    #[test]
    fn rejects_kink_and_wrong_sign_bound_and_scale_traps_directly() {
        if !available() {
            return;
        }
        let (p, s) = generated("variable x, z; equation o; o.. z =e= sqr(x) + x - abs(x);");
        assert!(matches!(
            certify(&p, &s, &[0.0, 0.0]),
            CertVerdict::FeasibleNonoptimal(RejectReason::KinkInEnclosure(_))
        ));
        assert!(matches!(
            certify(&p, &s, &[-1.0, -1.0]),
            CertVerdict::Certified(_)
        ));

        let (p, s) =
            generated("positive variable x; variable z; equation o; o.. z =e= sqr(x) - 1e-12*x;");
        assert!(matches!(
            certify(&p, &s, &[0.0, 0.0]),
            CertVerdict::FeasibleNonoptimal(_)
        ));
        assert!(matches!(
            certify(&p, &s, &[-2.5e-25, 5e-13]),
            CertVerdict::Certified(_)
        ));

        let (p, s) =
            generated("variable x, z; x.lo = 0; x.up = 1e6; equation o; o.. z =e= sqr(x - 1e-3);");
        assert!(matches!(
            certify(&p, &s, &[1e-6, 2e-3]),
            CertVerdict::FeasibleNonoptimal(_)
        ));
        assert!(matches!(
            certify(&p, &s, &[0.0, 1e-3]),
            CertVerdict::Certified(_)
        ));

        let (p, s) = generated("variable x, z; equation o; o.. z =e= sqr(x - 1e-9);");
        assert!(matches!(
            certify(&p, &s, &[1e-18, 0.0]),
            CertVerdict::FeasibleNonoptimal(_)
        ));
        assert!(matches!(
            certify(&p, &s, &[0.0, 1e-9]),
            CertVerdict::Certified(_)
        ));
    }

    #[test]
    fn cancellation_infeasible_is_violated_while_large_stock_is_certified() {
        if !available() {
            return;
        }
        let (p, s) = generated(
            "variables x, u, v, z; u.lo=0; v.lo=0; equations a, b, o;
             o.. z =e= sqr(x - 4000000); a.. u - v =l= x; b.. u - v =g= x + 7;",
        );
        let at = |name: &str| p.cols.iter().position(|c| c.name == name).unwrap();
        let mut x = vec![0.; p.cols.len()];
        (x[at("z")], x[at("u")], x[at("v")], x[at("x")]) =
            (0.0, 100002000000.25601, 99997999999.74399, 4000000.0);
        assert!(matches!(
            check_primal(&p, &x),
            PrimalVerdict::Violated { .. }
        ));
        assert!(matches!(certify(&p, &s, &x), CertVerdict::Infeasible(_)));

        let (p, s) =
            generated("variables x, z; equations o, c; o.. z =e= -sqr(x); c.. sqr(x) =e= 0;");
        assert_eq!(
            check_primal(&p, &[0.0, 0.0]),
            PrimalVerdict::VerifiedFeasible
        );
        assert!(matches!(
            certify(&p, &s, &[0.0, 0.0]),
            CertVerdict::FeasibleNonoptimal(_)
        ));
    }

    #[test]
    fn direct_certify_is_invariant_under_power_of_two_scaling_and_permutation() {
        if !available() {
            return;
        }
        let scales = [2f64.powi(-10), 1.0, 2f64.powi(10)];
        for &cs in &scales {
            for &rs in &scales {
                for &os in &scales {
                    for perm in [false, true] {
                        let decl = if perm {
                            "positive variables y, x; variable z; equations c, o;"
                        } else {
                            "positive variables x, y; variable z; equations o, c;"
                        };
                        let (p, s) = generated(&format!(
                            "{decl}
                             o.. z =e= ({os:.17e})*(sqr(({cs:.17e})*x - 2) + sqr(({cs:.17e})*y - 3));
                             c.. ({rs:.17e})*(({cs:.17e})*x + 2*({cs:.17e})*y) =e= ({rs:.17e})*5;"
                        ));
                        let at = |name: &str| p.cols.iter().position(|c| c.name == name).unwrap();
                        let mut x = vec![0.; p.cols.len()];
                        (x[at("x")], x[at("y")], x[at("z")]) = (1.4 / cs, 1.8 / cs, 1.8 * os);
                        assert!(matches!(certify(&p, &s, &x), CertVerdict::Certified(_)));
                        (x[at("x")], x[at("y")], x[at("z")]) = (1.0 / cs, 2.0 / cs, 2.0 * os);
                        assert!(matches!(
                            certify(&p, &s, &x),
                            CertVerdict::FeasibleNonoptimal(_)
                        ));
                    }
                }
            }
        }
    }

    #[test]
    fn rejects_review_counterexamples_and_preserves_gate_contracts() {
        if !available() {
            return;
        }
        // Loose bound manufacturing stationarity (500 units of slack on x.up = 100000500).
        let (p, s) =
            generated("variables x, z; x.up = 100000500; equation o; o.. z =e= exp(-(x - 1e8));");
        assert!(matches!(
            certify(&p, &s, &[1.0, 1e8]),
            CertVerdict::FeasibleNonoptimal(_)
        ));

        // Weak negative curvature concealed by +1e-6 shift: min sqr(x-1) - 2^-22*sqr(y-1) at (1,1).
        let (p, s) = generated(
            "variables x, y, z; equation o; o.. z =e= sqr(x - 1) - power(2, -22)*sqr(y - 1);",
        );
        let at = |name: &str| p.cols.iter().position(|c| c.name == name).unwrap();
        let mut x = vec![0.; p.cols.len()];
        (x[at("z")], x[at("x")], x[at("y")]) = (0.0, 1.0, 1.0);
        assert!(matches!(
            certify(&p, &s, &x),
            CertVerdict::FeasibleNonoptimal(_)
        ));

        // Additive-term cancellation must not inflate D_x and hide asymptote gradient.
        let (p, s) = generated(
            "variables x, z; equation o; o.. z =e= exp(-(x - 1e8)) + (x - 1e8) - (x - 1e8);",
        );
        assert!(matches!(
            certify(&p, &s, &[(-21f64).exp(), 100000021.0]),
            CertVerdict::FeasibleNonoptimal(_)
        ));

        // Objective-rescaling exemptions must not certify off-optimum tiny objectives.
        let (p, s) =
            generated("variables x, z; equation o; o.. z =e= power(2, -20)*sqr(x - 1e-4);");
        let v1 = 2f64.powi(-20) * (1e-3 - 1e-4_f64).powi(2);
        assert!(matches!(
            certify(&p, &s, &[v1, 1e-3]),
            CertVerdict::FeasibleNonoptimal(_)
        ));

        let (p, s) =
            generated("variables x, z; equation o; o.. z =e= power(2, -12)*sqr(x - 1e-9);");
        let v2 = 2f64.powi(-12) * 1e-18;
        assert!(matches!(
            certify(&p, &s, &[v2, 2e-9]),
            CertVerdict::FeasibleNonoptimal(_)
        ));

        // Strict primal check on incoming 7 preserves solve_status (7/2 -> 6/2) on violation.
        let (p, s) =
            generated("variables x, z; equations o, c; o.. z =e= x; c.. power(2, -24)*x =e= 0;");
        let at = |name: &str| p.cols.iter().position(|c| c.name == name).unwrap();
        let mut x = vec![0.; p.cols.len()];
        (x[at("z")], x[at("x")]) = (1.0, 1.0);
        assert!(matches!(
            check_primal(&p, &x),
            PrimalVerdict::Violated { .. }
        ));
        let sol = Solution {
            solver: "ipopt".into(),
            model_status: 7,
            solve_status: 2,
            primal: x,
            ..Solution::default()
        };
        let gated = gate(&p, &s, &sol).expect("violated incoming 7 must downgrade to 6");
        assert_eq!((gated.model_status, gated.solve_status), (6, 2));

        // Solver-supplied `unchecked` metadata must never override a rejected certificate.
        let (p, s) = generated("variables x, z; equation o; o.. z =e= power(x, 3);");
        let sol = Solution {
            solver: "auglag".into(),
            model_status: 2,
            solve_status: 1,
            primal: vec![0.0, 0.0],
            unchecked: Some("solver metadata"),
            ..Solution::default()
        };
        let gated =
            gate(&p, &s, &sol).expect("cubic saddle must still downgrade despite unchecked");
        assert_eq!((gated.model_status, gated.solve_status), (7, 4));
    }

    #[test]
    fn delta_review_counterexamples_and_zero_minima() {
        if !available() {
            return;
        }
        let at = |p: &Problem, name: &str| p.cols.iter().position(|c| c.name == name).unwrap();

        // 1. Valid minima at x* = 0 with pure-rounding gradient must remain Certified.
        let (p, s) = generated("variables x, z; equation o; o.. z =e= exp(x) - x;");
        for &xv in &[1e-16_f64, -5.5e-17, 8.9e-15] {
            let mut x = vec![0.; p.cols.len()];
            (x[at(&p, "z")], x[at(&p, "x")]) = (xv.exp() - xv, xv);
            assert!(
                matches!(certify(&p, &s, &x), CertVerdict::Certified(_)),
                "exp(x)-x at {xv:e}"
            );
        }
        let (p, s) = generated("variables x, z; equation o; o.. z =e= exp(x) + exp(-x);");
        for &xv in &[1e-16_f64, -1.5e-16, 1.2e-15] {
            let mut x = vec![0.; p.cols.len()];
            (x[at(&p, "z")], x[at(&p, "x")]) = (xv.exp() + (-xv).exp(), xv);
            assert!(
                matches!(certify(&p, &s, &x), CertVerdict::Certified(_)),
                "exp(x)+exp(-x) at {xv:e}"
            );
        }

        // 2. Cancelling asymptote at 1e8 + {30, 33, 40, 43} (affine and nonlinear cancellation).
        let (p, s) = generated(
            "variables x, z; equation o; o.. z =e= exp(-(x - 1e8)) + (x - 1e8) - (x - 1e8);",
        );
        for &off in &[30.0_f64, 33.0, 40.0, 43.0] {
            let xv = 1e8 + off;
            assert!(
                matches!(
                    certify(&p, &s, &[(-off).exp(), xv]),
                    CertVerdict::FeasibleNonoptimal(_)
                ),
                "affine-cancel asymptote at 1e8+{off}"
            );
        }
        let (p, s) = generated(
            "variables x, z; equation o; o.. z =e= exp(-(x - 1e8)) + sqr(x - 1e8) - sqr(x - 1e8);",
        );
        assert!(matches!(
            certify(&p, &s, &[(-33f64).exp(), 1e8 + 33.0]),
            CertVerdict::FeasibleNonoptimal(_)
        ));

        // 3. Kink-branch separation (binary64 5.55e-17 error on exact tie) & non-tied near-kink.
        let (p, s) = generated(
            "variables x, z; equation o;
             o.. z =e= sqr(abs(x - 1)) + min(0, 3*(sqr(x)/10) - (3*power(x, 3))/10);",
        );
        assert!(matches!(
            certify(&p, &s, &[0.0, 1.0]),
            CertVerdict::FeasibleNonoptimal(_)
        ));
        let (p, s) = generated(
            "variables x, y, z; equation o;
             o.. z =e= max(sqr(y - 1), 2*sqr(y - 1)) + sqr(x - 1) + min(0, x - 1);",
        );
        let mut x = vec![0.; p.cols.len()];
        let xv = 1.000000004_f64;
        (x[at(&p, "z")], x[at(&p, "x")], x[at(&p, "y")]) = ((xv - 1.0).powi(2), xv, 1.0);
        assert!(matches!(
            certify(&p, &s, &x),
            CertVerdict::FeasibleNonoptimal(_)
        ));

        // 4. Steps-toward-zero exemption must not leak an unrelated column's large scale.
        let (p, s) =
            generated("variables x, y, z; equation o; o.. z =e= sqr(x - 1e-4) + sqr(y - 1e3);");
        let mut x = vec![0.; p.cols.len()];
        (x[at(&p, "z")], x[at(&p, "x")], x[at(&p, "y")]) = ((9e-4_f64).powi(2), 1e-3, 1e3);
        assert!(matches!(
            certify(&p, &s, &x),
            CertVerdict::FeasibleNonoptimal(_)
        ));
        let (p, s) = generated(
            "variables x, y, z; equation o; o.. z =e= power(2, -20)*sqr(x - 1e-4) + sqr(y - 1);",
        );
        let mut x = vec![0.; p.cols.len()];
        (x[at(&p, "z")], x[at(&p, "x")], x[at(&p, "y")]) =
            (2f64.powi(-20) * (9e-4_f64).powi(2), 1e-3, 1.0);
        assert!(matches!(
            certify(&p, &s, &x),
            CertVerdict::FeasibleNonoptimal(_)
        ));

        // 5. Large coordinate must not hide negative curvature in dense_reduced_check.
        for (src, xv, yv) in [
            (
                "variables x, y, z; equation o; o.. z =e= sqr(x - 1e4) - power(2, -22)*sqr(y - 1);",
                1e4,
                1.0,
            ),
            (
                "variables x, y, z; equation o; o.. z =e= sqr(x - 1e8) - sqr(y - 1);",
                1e8,
                1.0,
            ),
        ] {
            let (p, s) = generated(src);
            let mut x = vec![0.; p.cols.len()];
            (x[at(&p, "z")], x[at(&p, "x")], x[at(&p, "y")]) = (0.0, xv, yv);
            assert!(
                matches!(certify(&p, &s, &x), CertVerdict::FeasibleNonoptimal(_)),
                "negative curvature hidden by large coordinate: {src}"
            );
        }

        // 6. Nonlinear RowLimits preserved on incoming 7 (7/2 -> 6/2 on scaled violation).
        let (p, s) = generated(
            "variables x, z; equations o, c; o.. z =e= x; c.. power(2, -24)*(sqr(x) - 4) =e= 0;",
        );
        let mut x = vec![0.; p.cols.len()];
        (x[at(&p, "z")], x[at(&p, "x")]) = (1.0, 1.0);
        let sol = Solution {
            solver: "ipopt".into(),
            model_status: 7,
            solve_status: 2,
            primal: x,
            ..Solution::default()
        };
        let gated =
            gate(&p, &s, &sol).expect("violated scaled nonlinear incoming 7 must downgrade to 6");
        assert_eq!((gated.model_status, gated.solve_status), (6, 2));

        // 7. Kink-branch loop propagates BudgetUnfinished when deadline expires.
        let (mut p, s) = generated(
            "variables w, y, z; w.lo = -1; w.up = 1; y.lo = -1; y.up = 1;
             equation o; o.. z =e= sqr(w) + sqr(y) - max(0, w*y);",
        );
        p.options.insert("reslim".into(), -1.0);
        let x = vec![0.; p.cols.len()];
        assert!(matches!(
            certify(&p, &s, &x),
            CertVerdict::BudgetUnfinished(_)
        ));

        // 8. Cancelling quadratics inflating grad_ulp must not bypass a material Newton step.
        let (p, s) = generated(
            "variables x, y, z; equation o;
             o.. z =e= sqr(x - 1) + sqr(y - 1024)
                 + 35184372088832*sqr(x) - 8796093022208*sqr(2*x);",
        );
        let mut x = vec![0.; p.cols.len()];
        (x[at(&p, "z")], x[at(&p, "x")], x[at(&p, "y")]) = (1.0, 2.0, 1024.0);
        assert!(matches!(
            certify(&p, &s, &x),
            CertVerdict::FeasibleNonoptimal(_)
        ));

        // 9. Unbounded zero-minima across tiny off-zero residuals must remain Certified.
        type ZeroCase = (&'static str, fn(f64) -> f64);
        let zero_cases: &[ZeroCase] = &[
            ("sqrt(1 + sqr(x))", |v| (1.0 + v * v).sqrt()),
            ("exp(x) - x", |v| v.exp() - v),
            ("exp(x) + exp(-x)", |v| v.exp() + (-v).exp()),
            ("log(1 + exp(x)) - 0.5*x", |v| {
                (1.0 + v.exp()).ln() - 0.5 * v
            }),
            ("power(2, -20)*(exp(x) - x)", |v| {
                2f64.powi(-20) * (v.exp() - v)
            }),
        ];
        for &(expr, eval_z) in zero_cases {
            let (p, s) = generated(&format!("variables x, z; equation o; o.. z =e= {expr};"));
            for &xv in &[-5.55e-17_f64, 3e-12, -2e-9, 1e-8] {
                let mut x = vec![0.; p.cols.len()];
                (x[at(&p, "z")], x[at(&p, "x")]) = (eval_z(xv), xv);
                assert!(
                    matches!(certify(&p, &s, &x), CertVerdict::Certified(_)),
                    "{expr} at {xv:e}"
                );
            }
        }
        let (p, s) =
            generated("variables x, y, z; equation o; o.. z =e= 1000*(exp(x) - x) + sqr(y - 1e3);");
        for &xv in &[-5.55e-17_f64, 3e-12, -2e-9, 1e-8] {
            let mut x = vec![0.; p.cols.len()];
            (x[at(&p, "z")], x[at(&p, "x")], x[at(&p, "y")]) = (1000.0 * (xv.exp() - xv), xv, 1e3);
            assert!(
                matches!(certify(&p, &s, &x), CertVerdict::Certified(_)),
                "1000*(exp(x)-x)+sqr(y-1e3) at {xv:e}"
            );
        }

        // 10. Nonlinear-cancellation asymptote window 1e8 + 28.0..30.0 must be rejected.
        let (p, s) = generated(
            "variables x, z; equation o;
             o.. z =e= exp(-(x - 1e8)) + sqr(x - 1e8) - sqr(x - 1e8);",
        );
        for step in 280..=300 {
            let off = f64::from(step) / 10.0;
            let xv = 1e8 + off;
            assert!(
                matches!(
                    certify(&p, &s, &[(-off).exp(), xv]),
                    CertVerdict::FeasibleNonoptimal(_)
                ),
                "nonlinear-cancel asymptote at 1e8+{off:.1}"
            );
        }
    }

    #[test]
    fn multipliers_return_to_constraints_let_go_too_early() {
        if !available() {
            return;
        }
        // Every plant at its limit: one price has to carry all six, and the
        // dearest sets it.
        let plants = |need: f64| {
            generated(&format!(
                "set g /1*6/; variables q(g), z; q.lo(g) = 10; q.up(g) = 50 + 10*ord(g);
                 equations o, need;
                 o.. z =e= sum(g, (1 + 0.5*ord(g))*sqr(q(g)) + 20*q(g));
                 need.. sum(g, q(g)) =g= {need};"
            ))
        };
        let full: [f64; 6] = [60., 70., 80., 90., 100., 110.];
        let cost = |q: &[f64]| -> f64 {
            q.iter()
                .enumerate()
                .map(|(g, q)| (1.5 + 0.5 * g as f64) * q * q + 20. * q)
                .sum()
        };
        let point = |p: &Problem, q: &[f64], name: &str| -> Vec<f64> {
            let mut q = q.iter();
            p.cols
                .iter()
                .map(|c| {
                    if c.name == name {
                        *q.next().unwrap()
                    } else {
                        0.
                    }
                })
                .collect()
        };
        for (need, right) in [(510., true), (509., false), (300., false)] {
            let (p, s) = plants(need);
            let mut x = point(&p, &full, "q");
            x[p.cols.iter().position(|c| c.name == "z").unwrap()] = cost(&full);
            let found = certify(&p, &s, &x);
            assert_eq!(
                matches!(found, CertVerdict::Certified(_)),
                right,
                "{need}: {found:?}"
            );
        }

        // Two ramps of zero width tie three periods together, and the price of
        // the peak has to travel along them.
        let (p, s) = generated(
            "set g /1*2/, t /1*3/; variables q(g,t), z; q.lo(g,t) = 0; q.up(g,t) = 100;
             equations o, rise(g,t), fall(g,t), need(t);
             o.. z =e= sum((g,t), ord(g)*sqr(q(g,t)));
             rise(g,t)$(ord(t) < 3).. q(g,t+1) - q(g,t) =l= 0;
             fall(g,t)$(ord(t) < 3).. q(g,t) - q(g,t+1) =l= 0;
             need(t).. sum(g, q(g,t)) =g= 60 + 30$(ord(t) = 2);",
        );
        for (q1, right) in [(60., true), (59., false), (70., false)] {
            let q2: f64 = 90. - q1;
            let mut x = point(&p, &[q1, q1, q1, q2, q2, q2], "q");
            x[p.cols.iter().position(|c| c.name == "z").unwrap()] = 3. * (q1 * q1 + 2. * q2 * q2);
            let found = certify(&p, &s, &x);
            assert_eq!(
                matches!(found, CertVerdict::Certified(_)),
                right,
                "{q1}: {found:?}"
            );
        }
    }

    #[test]
    fn a_small_miss_needs_a_feasible_point_beside_it() {
        if !available() {
            return;
        }
        let at = |p: &Problem, name: &str| p.cols.iter().position(|c| c.name == name).unwrap();
        // A reported sum of squares of 5e6 that a solver leaves 3e-6 open. With a
        // ceiling the squares themselves have to give way.
        for ceiling in ["", "r.up = 5000000;"] {
            let (p, s) = generated(&format!(
                "variables x, y, r, z; {ceiling} equations o, d;
                 o.. z =e= sqr(x - 3000); d.. r =e= sqr(x)/3 + 2*sqr(y);"
            ));
            let mut v = vec![0.; p.cols.len()];
            (v[at(&p, "x")], v[at(&p, "y")]) = (3000., 1000.);
            for miss in [3e-6, -3e-6] {
                v[at(&p, "r")] = 5e6;
                // Move the squares and not the report.
                v[at(&p, "y")] = (1e6 + miss / 2_f64).sqrt();
                let found = certify(&p, &s, &v);
                assert!(
                    matches!(found, CertVerdict::Certified(_)),
                    "{ceiling} {miss:e}: {found:?}"
                );
            }
        }
        // The same miss can hide that the rows contradict each other, in every unit
        // of a row. Nothing within a move of 1e-9 repairs that.
        for (rows, at_x) in [
            (
                "a.. u - v =l= x; b.. u - v =g= x + 4e-6;",
                [4., 5e6 + 4. + 2e-6, 5e6],
            ),
            (
                "a.. u - v =l= x; b.. u - v =g= x + 1e-4;",
                [4., 5e6 + 4. + 5e-5, 5e6],
            ),
            (
                "a.. 0.001*u - 0.001*v =l= 0.001*x; b.. u - v =g= x + 1e-4;",
                [4., 1e8 + 4. + 9.78e-5, 1e8],
            ),
            (
                "a.. 0.001*(u - v - x) =l= 0; b.. u - v - x - 2.3e-6 =g= 0;",
                [4., 1e8 + 4. + 1.2e-6, 1e8],
            ),
            (
                "u.lo = 1000; a.. sqr(x) =l= 1e6; b.. x - 1e5*(u - 1000) =g= 1000 + 9e-7;",
                [1000. + 9e-7, 1000., 0.],
            ),
        ] {
            let (p, s) = generated(&format!(
                "variables x, u, v, z; equations o, a, b; o.. z =e= sqr(x - 4) + 0*v; {rows}"
            ));
            let mut w = vec![0.; p.cols.len()];
            for (name, value) in ["x", "u", "v"].into_iter().zip(at_x) {
                if let Some(j) = p.cols.iter().position(|c| c.name == name) {
                    w[j] = value;
                }
            }
            w[at(&p, "z")] = (w[at(&p, "x")] - 4_f64).powi(2);
            let found = certify(&p, &s, &w);
            assert!(
                !matches!(found, CertVerdict::Certified(_)),
                "{rows}: {found:?}"
            );
            assert!(!feasible_beside(&p, &w, &|_| false), "{rows}");
        }
        // Terms of fixed columns cancel. They are no reason to let the rest miss more.
        for (gap, level, right) in [
            (1e-11, 0., false),
            (1e-13, 0., false),
            (1e-13, 0.5, false),
            (1e-20, 0., false),
            (0., 0., true),
        ] {
            let (p, _) = generated(&format!(
                "variables x, y, z; equations o, a, b; y.fx = 1; o.. z =e= sqr(x);
                 a.. 1e9*y - 1e9 + 0.000001*(x - {level}) =l= 0;
                 b.. 1e9*y - 1e9 + 0.000001*(x - {level}) =g= {gap:e};"
            ));
            let mut v = vec![0.; p.cols.len()];
            (v[at(&p, "x")], v[at(&p, "y")]) = (level, 1.);
            v[at(&p, "z")] = level * level;
            assert_eq!(
                feasible_beside(&p, &v, &|_| false),
                right,
                "{gap:e} {level}"
            );
        }
        // A repair that changes the objective by more than 1e-6 is none.
        let (p, s) = generated(
            "variables x, y, z; equations o, d; x.lo = 0;
             o.. z =e= 1e4*x; d.. x - sqr(y) =g= 0; y.fx = 1000;",
        );
        let mut v = vec![0.; p.cols.len()];
        (v[at(&p, "x")], v[at(&p, "y")]) = (1e6 - 3e-6, 1000.);
        v[at(&p, "z")] = 1e4 * v[at(&p, "x")];
        assert!(matches!(certify(&p, &s, &v), CertVerdict::Infeasible(_)));
    }

    #[test]
    fn the_last_step_to_a_feasible_point_keeps_bounds_and_the_size_of_the_move() {
        if !available() {
            return;
        }
        // w <= top and w >= top + gap, by less than the spacing of the levels. In the
        // rows, half a spacing more on w hides that. Mirrored, w >= -top.
        let two = |k| 2_f64.powi(k);
        for (top, gap, unit, need, right) in [
            (1e12, two(-13), 1., two(-13), false),
            (two(40), two(-12), 1., two(-12), false),
            (two(36), two(-16), 1., two(-16), false),
            // Here the move is small enough and only the bound forbids it.
            (two(30), two(-22), 1024., two(-22), false),
            // The bound itself holds all rows, one spacing away.
            (two(30), two(-22), 1024., 0., true),
            (two(36), two(-16), 1., 0., false),
        ] {
            for (side, cost, maximize) in [
                (1., 0., false),
                (1., 1e-20, false),
                (-1., 0., false),
                (-1., 1e-20, false),
                (1., 0., true),
                (1., 1e-20, true),
                (-1., 0., true),
                (-1., 1e-20, true),
            ] {
                let (bound, sense) = if side > 0. { ("up", "g") } else { ("lo", "l") };
                let (p, mut s) = generated(&format!(
                    "variables w, u, v, z; equations o, a, b; w.l = 1; u.l = 1; v.l = 1;
                     w.{bound} = {:?}; o.. z =e= {cost:e}*w;
                     a.. {unit}*w =e= {unit}*u - {unit}*v; b.. u - v ={sense}= {:?};",
                    side * top,
                    side * (top + need),
                ));
                s.maximize = maximize;
                let x: Vec<f64> = p
                    .cols
                    .iter()
                    .map(|c| match c.name.as_str() {
                        "w" => side * (top - gap),
                        "u" => side * 2. * top,
                        "v" => side * top,
                        _ => cost * side * (top - gap),
                    })
                    .collect();
                let main = certify_inner(&p, &s, &x, true, false, Instant::now());
                let case = format!("{top:e} {gap:e} {need:e} {side} {cost} {maximize}");
                assert!(!matches!(main, CertVerdict::Certified(_)), "{case}");
                assert_eq!(feasible_beside(&p, &x, &|_| false), right, "{case}");
                // Out of time it says no.
                assert!(!feasible_beside(&p, &x, &|_| true), "{case}");
                let verdict = certify(&p, &s, &x);
                if right {
                    assert!(matches!(verdict, CertVerdict::Certified(_)), "{case}");
                } else {
                    assert_eq!(format!("{verdict:?}"), format!("{main:?}"), "{case}");
                }
            }
        }
    }

    #[test]
    fn a_feasible_point_counts_with_the_curvature_of_its_rows() {
        if !available() {
            return;
        }
        // No solution if the square has to be negative, by 2e-6. At one spacing below its
        // zero the slope promises twice what it holds, and the square takes back a part.
        let at = |name: &str| match name {
            "w" => 2_f64.powi(29) - 2_f64.powi(-22),
            "r" | "v" => 2_f64.powi(33),
            _ => 0.,
        };
        for (room, right) in [("-2**(-19)", false), ("2**(-19)", true)] {
            for cost in ["0*w", "1e-20*w"] {
                let (p, s) = generated(&format!(
                    "variables w, r, v, z; equations o, a, b; w.l = 1; r.l = 1; v.l = 1;
                     o.. z =e= {cost}; a.. r - v =g= 16777216*sqr(w - 536870912);
                     b.. r - v =l= {room};"
                ));
                let x: Vec<f64> = p.cols.iter().map(|c| at(&c.name)).collect();
                assert_eq!(feasible_beside(&p, &x, &|_| false), right, "{room} {cost}");
                if !right {
                    assert!(
                        matches!(certify(&p, &s, &x), CertVerdict::Infeasible(_)),
                        "{room} {cost}"
                    );
                }
            }
        }
    }

    #[test]
    fn the_second_look_confirms_convex_problems_only() {
        if !available() {
            return;
        }
        // The price of r0 is zero but for rounding. Along r1 the cost falls on both
        // sides of a = 40 if it is concave.
        for (cost, maximize, right) in [
            ("80*a - sqr(a)", false, false),
            ("80*a - sqr(a)", true, true),
            ("sqr(a) - 80*a", false, true),
            ("sqr(a) - 80*a", true, false),
        ] {
            let (p, mut s) = generated(&format!(
                "variables a, b, z; a.lo = 12; a.up = 72; equations o, r0, r1;
                 o.. z =e= {cost}; r0.. b =l= 1.25; r1.. 1000*a + 32000*b =e= 80000;"
            ));
            s.maximize = maximize;
            let x: Vec<f64> = p
                .cols
                .iter()
                .map(|c| match c.name.as_str() {
                    "a" => 40. - 1e-8,
                    "b" => 1.25,
                    _ if cost.starts_with('8') => 1600.,
                    _ => -1600.,
                })
                .collect();
            let found = certify(&p, &s, &x);
            assert_eq!(
                matches!(found, CertVerdict::Certified(_)),
                right,
                "{cost} {maximize}: {found:?}"
            );
        }
        // All plants at their limits, with a second sum of squares. Each of these is
        // the only point, so a right optimum. The proof needs every row to bend the
        // right way, and a report may bend either way.
        for (more, right) in [
            ("d.. r =e= sum(g, sqr(q(g)));", true),
            ("d.. r =e= -sum(g, sqr(q(g)));", true),
            ("d.. r =e= sum(g, sin(q(g)));", true),
            ("d.. sum(g, sqr(q(g))) =l= 45101;", true),
            ("d.. sum(g, sqr(q(g))) =g= 45099;", false),
            ("d.. sum(g, sqr(q(g))) =e= 45100;", false),
        ] {
            let (p, s) = generated(&format!(
                "set g /1*6/; variables q(g), r, z; q.lo(g) = 10; q.up(g) = 50 + 10*ord(g);
                 equations o, need, d;
                 o.. z =e= sum(g, (1 + 0.5*ord(g))*sqr(q(g)) + 20*q(g));
                 need.. sum(g, q(g)) =g= 510; {more}"
            ));
            let mut full = [60_f64, 70., 80., 90., 100., 110.].into_iter();
            let report: f64 = if more.contains("sin") {
                full.clone().map(f64::sin).sum()
            } else if more.contains('-') {
                -45_100.
            } else {
                45_100.
            };
            let v: Vec<f64> = p
                .cols
                .iter()
                .map(|c| match c.name.as_str() {
                    "q" => full.next().unwrap(),
                    "r" if more.contains(" r ") => report,
                    "z" => 149_100.,
                    _ => 0.,
                })
                .collect();
            let found = certify(&p, &s, &v);
            assert_eq!(
                matches!(found, CertVerdict::Certified(_)),
                right,
                "{more}: {found:?}"
            );
        }
    }

    #[test]
    fn out_of_time_the_second_look_leaves_the_refusal() {
        if !available() {
            return;
        }
        // The report r misses by 3e-6 of 5e6, which the first look refuses.
        let (mut p, s) =
            generated("variables y, r, z; equations o, d; o.. z =e= 0*y; d.. r =e= 5*sqr(y);");
        let x: Vec<f64> = p
            .cols
            .iter()
            .map(|c| match c.name.as_str() {
                "y" => 1000.,
                "r" => 5e6 + 3e-6,
                _ => 0.,
            })
            .collect();
        assert!(matches!(certify(&p, &s, &x), CertVerdict::Certified(_)));
        p.options.insert("reslim".into(), -1.);
        assert!(matches!(certify(&p, &s, &x), CertVerdict::Infeasible(_)));
    }

    #[test]
    fn a_level_off_its_optimum_stays_unconfirmed_if_the_objective_hardly_changes() {
        if !available() {
            return;
        }
        // The cost of x is almost flat at its optimum 0. At 0.02 it changes the
        // objective by 1e-12 of its value only, but the level is wrong.
        let (p, s) = generated(
            "positive variable x; variables y, z; equation o;
             o.. z =e= 4000 + 1e-4*x**2.6 + sqr(y - 3);",
        );
        let at = |name: &str| p.cols.iter().position(|c| c.name == name).unwrap();
        let mut v = vec![0.; p.cols.len()];
        v[at("y")] = 3.;
        for (x, right) in [(0_f64, true), (0.02, false)] {
            v[at("x")] = x;
            v[at("z")] = 4000. + 1e-4 * x.powf(2.6);
            let found = certify(&p, &s, &v);
            assert_eq!(
                matches!(found, CertVerdict::Certified(_)),
                right,
                "{x}: {found:?}"
            );
        }
    }

    #[test]
    fn a_second_look_needs_a_feasible_point_and_a_convex_problem() {
        if !available() {
            return;
        }
        // All plants at their limits again, which the first look refuses. So nothing
        // it lets pass elsewhere may come back with them.
        for (more, need, right) in [
            ("", "510", true),
            // The limits add up to 510.
            ("", "510.0000000001", false),
            ("", "510.0000009", false),
            // y falls away from zero, at the fourth order of x only.
            ("- 1e-12*sqr(y)", "510", false),
            ("- sqr(y)", "510", false),
            ("+ sqr(y)", "510", true),
        ] {
            let (p, s) = generated(&format!(
                "set g /1*6/; variables q(g), x, y, z; q.lo(g) = 10; q.up(g) = 50 + 10*ord(g);
                 equations o, need, curve;
                 o.. z =e= sum(g, (1 + 0.5*ord(g))*sqr(q(g)) + 20*q(g)) {more};
                 need.. sum(g, q(g)) =g= {need}; curve.. y =e= 1e-9*{};",
                if more.starts_with('+') { "x" } else { "sqr(x)" }
            ));
            let mut full = [60., 70., 80., 90., 100., 110.].into_iter();
            let v: Vec<f64> = p
                .cols
                .iter()
                .map(|c| match c.name.as_str() {
                    "q" => full.next().unwrap(),
                    "z" => 149_100.,
                    _ => 0.,
                })
                .collect();
            let found = certify(&p, &s, &v);
            assert_eq!(
                matches!(found, CertVerdict::Certified(_)),
                right,
                "{more} {need}: {found:?}"
            );
        }
        // Corners without a minimum, met up to the accuracy of a solver. Their prices
        // are zero, but come out as 1e-12 of slopes that cancel, or belong to a column
        // near zero whose own slope is left over.
        for (rows, at) in [
            (
                "a.lo = 0; a.up = 5; b.lo = 0; b.up = 19; equations o, r1, r2, r3, r4;
                 o.. z =e= 4*sqr(a) + 8*a*b + 3*sqr(b) + 4*a*c + 4*b*c + sqr(c) - 8*a - 8*b
                     - 4*c;
                 r1.. 2*b + c - a =l= 2; r2.. d =e= 0; r3.. a =l= 5; r4.. b =l= 19;",
                [
                    4.4933523572076604e-11,
                    7.212642936304231e-11,
                    1.9999999998375033,
                    0.,
                ],
            ),
            (
                "a.lo = 0; a.up = 80; equations o, r1, r2, r3, r4, r5;
                 o.. z =e= -3.125e-6*sqr(a) + 3e-4*sqr(b) - 0.0512*sqr(c) + 0.0032*sqr(d)
                     - 2.5e-4*a + 8e-4*b - 0.1792*c - 0.04*d;
                 r1.. 32000*c - 1000*b + 8000*d =l= 2000;
                 r2.. 0.125*a + b + 32*c + 4*d =l= 8;
                 r3.. 0.0125*a - 0.1*b + 9.6*c + 2*d =l= 1;
                 r4.. 0.0125*a + 0.1*b - 1.6*c + 0.8*d =l= 0;
                 r5.. 25*a - 3200*c =l= -400;",
                [
                    1.6878778689264886e-11,
                    2.0000000001698632,
                    0.12499999999365943,
                    -8.443100823368466e-13,
                ],
            ),
        ] {
            let (p, s) = generated(&format!("variables a, b, c, d, z; {rows}"));
            let mut v: Vec<f64> = p
                .cols
                .iter()
                .map(|c| "abcd".find(c.name.as_str()).map_or(0., |k| at[k]))
                .collect();
            let j = p.cols.iter().position(|c| c.name == "z").unwrap();
            let o = p.rows.iter().find(|r| r.name == "o").unwrap();
            let miss = o.residual(&v).unwrap();
            v[j] = miss;
            if o.residual(&v).unwrap().abs() > 1e-12 {
                v[j] = -miss;
            }
            let found = certify(&p, &s, &v);
            assert!(
                matches!(found, CertVerdict::FeasibleNonoptimal(_)),
                "{rows}: {found:?}"
            );
        }
    }

    #[test]
    fn a_price_left_by_rounding_holds_nothing() {
        if !available() {
            return;
        }
        for (source, at, right) in [
            // Along 3*b = a the objective is -3*sqr(a). The price of a >= 0 is zero.
            (
                "a.lo = 0; equations o, r; o.. z =e= -3*sqr(a) + 6*a - 18*b; r.. 3*b - a =l= 0;",
                [0., 0., 0., 0.],
                false,
            ),
            // The same with a bound on z, and with a price of 1 instead of zero.
            (
                "a.lo = 0; z.lo = -1e12; equations o, r;
                 o.. z =e= -3*sqr(a) + 6*a - 18*b; r.. 3*b - a =l= 0;",
                [0., 0., 0., 0.],
                false,
            ),
            (
                "a.lo = 0; equations o, r; o.. z =e= -3*sqr(a) + 7*a - 18*b; r.. 3*b - a =l= 0;",
                [0., 0., 0., 0.],
                true,
            ),
            // A curved row that takes back 2*sqr(a)/3, or more than the 3*sqr(a).
            (
                "a.lo = 0; equations o, r;
                 o.. z =e= -3*sqr(a) + 6*a - 18*b; r.. 3*b + sqr(b) - a =l= 0;",
                [0., 0., 0., 0.],
                false,
            ),
            (
                "a.lo = 0; equations o, r;
                 o.. z =e= -3*sqr(a) + 6*a - 18*b; r.. 3*b + 5*sqr(b) - a =l= 0;",
                [0., 0., 0., 0.],
                true,
            ),
            // The prices are level along the row, and 4*a*c falls with a*c < 0.
            (
                "equations o, r; o.. z =e= 4*a*c + 3*sqr(b) - 3006*b - 2000*c;
                 r.. 3*b + 2*c =e= 3;",
                [0., 1., 0., -3003.],
                false,
            ),
            // A real price of 15 next to one of 1e14 holds its bound.
            (
                "b.lo = 0; d.lo = 0; a.up = 5.4; d.up = 11; equations o, r;
                 o.. z =e= -5*a*b - 30*a*c - 20*sqr(b) + 20*b*c + 100000000000012*b + 20*sqr(c)
                     - 20*c*d + 199999999999982*c + 15*sqr(d);
                 r.. 10000*b + 20000*c =g= 0;",
                [-0.6, 0., 0., 0.],
                true,
            ),
            // Convex with every price zero.
            (
                "a.lo = 0; b.lo = 0; equations o, r; o.. z =e= sqr(a - b); r.. a + b =g= 0;",
                [0., 0., 0., 0.],
                true,
            ),
        ] {
            let (p, s) = generated(&format!("variables a, b, c, d, z; {source}"));
            let x: Vec<f64> = p
                .cols
                .iter()
                .map(|c| match c.name.as_str() {
                    "a" => at[0],
                    "b" => at[1],
                    "c" => at[2],
                    "z" => at[3],
                    _ => 0.,
                })
                .collect();
            let found = certify(&p, &s, &x);
            assert_eq!(
                matches!(found, CertVerdict::Certified(_)),
                right,
                "{source}: {found:?}"
            );
        }
    }

    #[test]
    fn a_step_that_proves_nothing_refuses_nothing() {
        if !available() {
            return;
        }
        for source in [
            // The step along the rows misses an equation by 1.
            "variables a, b, z; a.lo = 0; a.up = 1; b.lo = 0; equations o, r, t;
             o.. z =e= b - sqr(a); r.. a + 1e15*b =e= 0; t.. b =e= 0;",
            // The Lagrangian falls, and the objective does not.
            "variables a, b, c, z; a.lo = 0; a.up = 2; equations o, r, s, t;
             o.. z =e= 6*a - 18*b + c + 0.01*sqr(a); r.. 3*b - a =l= 0;
             s.. c - 7.1*sqr(c) + sqr(a)/0.9 =g= 0; t.. c =g= 0;",
            "variables a, b, z; b.up = 0; equations o, r, s; o.. z =e= 4*sqr(a) + 2*a - 6*b;
             r.. 3*b =l= a + 5*sqr(a); s.. 3*b =l= a + sqr(a);",
            // Terms of 1e14 cancel and leave a slope of 1.
            "variables a, z; a.lo = 0; a.up = 1; equations o;
             o.. z =e= 1e14*sqr(a + 1) - 1e14*sqr(a + 1) + a - 0.1*sqr(a);",
            "variables a, z; a.lo = 0; a.up = 1; equations o;
             o.. z =e= 1e14*sqr(a + 1) - 1e14*sqr(a + 1) + a - 2*sqr(a);",
            // A better point lies far away, and no path leads there.
            "variables a, b, z; a.lo = 0; a.up = 1; equations o, r, s;
             o.. z =e= 6*a - 18*b - 3*sqr(a); r.. 3*b - a =l= 0; s.. sqr(a)*(0.7 - a) =l= 0;",
        ] {
            let (p, s) = generated(source);
            let found = certify(&p, &s, &vec![0.; p.cols.len()]);
            assert!(
                matches!(found, CertVerdict::Certified(_)),
                "{source}: {found:?}"
            );
        }
    }

    /// Many limits to hold or not, in many sets: the work stays below its limit.
    #[test]
    fn the_search_for_a_better_point_is_bounded() {
        if !available() {
            return;
        }
        let sets = |n: usize| {
            format!(
                "set i /1*{n}/; parameter k(i); k(i) = 3.5 + ord(i)*1e-3; positive variable a(i);
                 variables b(i), c(i), z; equations o, r(i), q(i), s(i); a.up(i) = 1;
                 o.. z =e= sum(i, b(i) - k(i)*sqr(a(i)) + 6*a(i) - 18*c(i));
                 r(i).. sqr(a(i)) =l= b(i); q(i).. 5*sqr(a(i)) =l= b(i); s(i).. 3*c(i) =l= a(i);"
            )
        };
        let cancel = "set i /1*180/; variables a(i), b(i), z; a.lo(i) = 0; a.up(i) = 1;
             equations o, r(i), s(i); r(i).. b(i) + sqr(b(i)) =e= 0; s(i).. sqr(a(i)) =l= 0;
             o.. z =e= sum(i, 1e14*sqr(a(i) + 1) - 1e14*sqr(a(i) + 1) + a(i) - 0.1*sqr(a(i)));";
        for source in [sets(10), sets(30), sets(60), sets(100), cancel.into()] {
            let (p, s) = generated(&source);
            BESIDE_DONE.set(0);
            let found = certify(&p, &s, &vec![0.; p.cols.len()]);
            assert!(
                matches!(found, CertVerdict::Certified(_)),
                "{source}: {found:?}"
            );
            // The step that goes over the limit is counted, but not done.
            let (done, n) = (BESIDE_DONE.get(), p.cols.len());
            println!("WORK {n} {done}");
            assert!(done > 0, "{source}: not searched");
            assert!(done <= BESIDE_WORK + 30 * n * n * n, "{source}: {done}");
        }
    }
}
