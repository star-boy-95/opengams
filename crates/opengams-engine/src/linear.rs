//! Convert a generated model to the solver's units and independently check
//! the result in original units before exposing the solution to statements.
mod branch;
pub(crate) mod interface;
mod ray;
mod recheck;
pub(crate) mod simplex;
mod tree;
use crate::ast::Solve;
use crate::error::{Diagnostic, Result, decided};
use crate::generate::Problem;
use crate::proof::certificate::{Certificate, small_problem};
use crate::results::Solution;
use crate::scaling;
use interface::Interface;
use num_traits::ToPrimitive;
use opengams_native::Linear;
use std::cell::OnceCell;

fn clean(x: f64, tol: f64) -> f64 {
    if x.abs() < tol { 0.0 } else { x }
}

pub fn solve(p: &Problem, s: &Solve, requested: &str) -> Result<Solution> {
    let start = crate::clock::Instant::now();
    let rate = OnceCell::new();
    let mut out = candidate(p, s, requested, &rate)?;
    if matches!(out.model_status, 1 | 4 | 8 | 10) && crate::proof::certificate::irrational(p) {
        confirm_written(p, s, requested, &mut out, start);
    }
    if matches!(out.model_status, 1 | 8)
        && crate::proof::certificate::agree(p, &out.primal) != Some(true)
        && !attained(p, s, &out)
    {
        unproven(&mut out);
    }
    // HiGHS may only know that a model is unbounded or infeasible (12).
    let open =
        matches!((out.model_status, out.solve_status), (7, 4) | (12, 1)) && out.primal.is_empty();
    if (open || out.model_status == 3)
        && let Some(rate) = rate
            .get_or_init(|| ray::rate(p, s))
            .or_else(|| slow_rate(p, s, &out))
    {
        out.model_status = 3;
        out.solve_status = 1;
        out.message = format!(
            "Model is unbounded: the objective improves by {} for each unit of the variable that \
             moves most, without end. If that is only rounding in the coefficients, give the \
             variables bounds",
            crate::arithmetic::general(rate)
        );
    }
    Ok(out)
}

/// The rate from the exact proof of an unbounded model. It also finds a
/// direction in which the objective hardly improves.
fn slow_rate(p: &Problem, s: &Solve, out: &Solution) -> Option<f64> {
    use crate::proof::exact_lp::{self, Verdict};
    if out.model_status != 3 || !small_problem(p) {
        return None;
    }
    match exact_lp::solve(p, s.maximize, 1.)?.verdict {
        Verdict::Unbounded { rate, .. } => rate.to_f64(),
        _ => None,
    }
}

/// Whether some point satisfies every row exactly, with the integers and
/// the objective of the claim. This tells large levels that the rational
/// coefficients determine from a contradiction. Irrational coefficients
/// would be rounded here, which can remove a contradiction.
fn attained(p: &Problem, s: &Solve, out: &Solution) -> bool {
    use crate::proof::exact_lp::{self, Verdict};
    if crate::proof::certificate::irrational(p) {
        return false;
    }
    let mut lp = p.clone();
    for (v, x) in lp.cols.iter_mut().zip(&out.primal) {
        if v.integer {
            v.integer = false;
            v.lo = x.round();
            v.up = v.lo;
        }
    }
    let Some(z) = out.objective else { return false };
    let Some(Verdict::Optimal { point, .. }) =
        exact_lp::solve(&lp, s.maximize, 5.).map(|r| r.verdict)
    else {
        return false;
    };
    let found = point.first().and_then(ToPrimitive::to_f64);
    found.is_some_and(|x| (x - z).abs() <= 1e-6 * z.abs().max(1.))
}

/// Repeat the proof of a claim for the irrational coefficients as written.
/// The solver and its proof have seen them rounded.
fn confirm_written(
    p: &Problem,
    s: &Solve,
    requested: &str,
    out: &mut Solution,
    start: crate::clock::Instant,
) {
    let limit = p.options.get("reslim").copied().unwrap_or(60.).min(60.);
    let left = || limit - start.elapsed().as_secs_f64();
    let tree = |claim: &Solution, nodes, seconds: f64| {
        let goal = if matches!(claim.model_status, 4 | 10) {
            tree::Goal::Empty
        } else if let Some(goal) = crate::proof::certificate::target(p, s.maximize, claim) {
            tree::Goal::Reach(goal)
        } else {
            return false;
        };
        let time = std::time::Duration::from_secs_f64(left().clamp(0., seconds));
        let limit = tree::Limit {
            nodes,
            work: f64::INFINITY,
            until: Some(crate::clock::Instant::now() + time),
        };
        tree::search(p, s, &goal, &limit) == tree::Outcome::Proven
    };
    let integer = p.cols.iter().any(|v| v.integer);
    let infeasible = matches!(out.model_status, 4 | 10);
    let mut confirmed = infeasible && tree::infeasible(p, s, deadline(p, start).until).is_some()
        || crate::proof::certificate::confirms_source(p, s.maximize, out).is_some()
        // One relaxation settles a claim without an integrality gap. For
        // the others repeat the whole proof on a weaker model, which has
        // stronger bounds than a plain search with the intervals.
        || tree(out, 1, 5.)
        || confirms_weaker(p, s, requested, out, left()).is_some()
        || integer && tree(out, 5000, 10.);
    // Exact arithmetic on long fractions may leave the optimum of a small
    // model open. Without a limit on the search that is not the answer.
    if out.model_status == 8
        && crate::proof::certificate::strict_gap(p)
        && !p.options.contains_key("nodlim")
        && left() > 0.
    {
        let claim = Solution {
            model_status: 1,
            ..out.clone()
        };
        if tree(&claim, 5000, 10.) {
            out.model_status = 1;
            out.bound = out.objective;
            out.gap = Some(0.);
            confirmed = true;
        }
    }
    if !confirmed {
        let found = integer && !infeasible && !out.primal.is_empty();
        unproven(out);
        // The point itself has been checked in the rows as written. Only
        // the bound is open.
        if found {
            out.model_status = 8;
            out.solve_status = 1;
        }
    }
}

/// The same limits on every computer, unless the time of the user ends.
fn deadline(p: &Problem, start: crate::clock::Instant) -> tree::Limit {
    let seconds = p.options.get("reslim").copied().unwrap_or(1e6);
    tree::Limit {
        nodes: 5000,
        work: 2e8,
        until: std::time::Duration::try_from_secs_f64(seconds)
            .ok()
            .and_then(|d| start.checked_add(d)),
    }
}

/// Prove a claim for a model that is slightly weaker than the written one,
/// whatever the exact value of its irrational coefficients.
fn confirms_weaker(
    p: &Problem,
    s: &Solve,
    requested: &str,
    claim: &Solution,
    left: f64,
) -> Option<()> {
    let mut weak = crate::proof::certificate::relaxation(p)?;
    if left <= 0. {
        return None;
    }
    weak.options.insert("reslim".into(), left);
    let found = candidate(&weak, s, requested, &OnceCell::new()).ok()?;
    if matches!(claim.model_status, 4 | 10) {
        return matches!(found.model_status, 4 | 10).then_some(());
    }
    let lower = match found.model_status {
        1 => Certificate::new(&weak, s.maximize, found.objective?)?.allowed(found.objective?)?,
        8 => signed(s, found.bound?)?,
        _ => return None,
    };
    (lower >= crate::proof::certificate::target(p, s.maximize, claim)?).then_some(())
}

fn signed(s: &Solve, x: f64) -> Option<crate::rational::Q> {
    crate::rational::Q::from_float(if s.maximize { -x } else { x })
}

/// How fast a model improves without end, once somebody asked for the proof.
/// It can take seconds, and a second try would end the same way.
type Rate = OnceCell<Option<f64>>;

fn candidate(p: &Problem, s: &Solve, requested: &str, rate: &Rate) -> Result<Solution> {
    let start = crate::clock::Instant::now();
    let integer = s.kind == "mip";
    if requested == "simplex" && integer || requested == "bnb" && !integer {
        return Err(Diagnostic::missing(
            s.line,
            "incompatible built-in linear solver",
        ));
    }
    let builtin = || {
        if !integer {
            return simplex::verified(p, s);
        }
        let out = branch::solve(p, s)?;
        if out.model_status == 1 && p.cols.iter().any(|v| v.integer) {
            recheck::check(p, s, out, start)
        } else {
            Ok(out)
        }
    };
    if matches!(requested, "simplex" | "bnb")
        || requested == "auto" && (scaling::needs_builtin(p) || !opengams_native::HAS_HIGHS)
    {
        let out = decided(builtin())?;
        // Wide ranges of coefficients can also defeat the simplex method.
        if s.kind == "lp"
            && requested == "auto"
            && opengams_native::HAS_HIGHS
            && let Some(failed) = &out
            && (failed.model_status, failed.solve_status) == (6, 4)
            && let Some(retry) = with_highs(p, s, failed.iterations, start)
        {
            return Ok(retry);
        }
        if out.is_some() || requested != "auto" || !opengams_native::HAS_HIGHS {
            return out.ok_or_else(|| {
                Diagnostic::gap(s.line, "the built-in linear solver found no answer")
            });
        }
    }
    let interface = match requested {
        "scipy" => Interface::Scipy,
        "clarabel" => Interface::Clarabel,
        _ => Interface::Highs,
    };
    let (mut out, settled) = external(p, s, interface, rate)?;
    let discrete = p.cols.iter().any(|v| v.integer);
    if out.model_status == 1 && discrete {
        // The provisional point may have a nearly closed switch carrying
        // flow. Challenge it before the final gate so a verified replacement
        // can still be returned within the original limits.
        let first = out.primal.clone();
        out = recheck::check(p, s, out, start)?;
        if !settled && out.primal == first {
            unproven(&mut out);
        }
    }
    if matches!(out.model_status, 1 | 8)
        && crate::proof::verify_export(p, &out, s.maximize, s.line).is_err()
    {
        // A certified bound does not certify the exported binary point.
        out.model_status = if discrete && !out.primal.is_empty() {
            6
        } else {
            12
        };
        out.solve_status = 4;
    }
    if requested == "auto"
        && (matches!(out.model_status, 6 | 12) || out.model_status == 7 && out.solve_status == 4)
        && small_problem(p)
        && let Some(second) = decided(builtin())?
        && (matches!(out.model_status, 6 | 12) || matches!(second.model_status, 1 | 3 | 4 | 8 | 10))
    {
        return Ok(second);
    }
    Ok(out)
}

/// An optimum that HiGHS finds and the checks confirm, within what is left
/// of the limits.
fn with_highs(p: &Problem, s: &Solve, used: i32, start: crate::clock::Instant) -> Option<Solution> {
    let option = |name, default| p.options.get(name).copied().unwrap_or(default);
    let seconds = option("reslim", 60.) - start.elapsed().as_secs_f64();
    let iterations = option("iterlim", 100_000.) - f64::from(used);
    if seconds <= 0. || iterations < 1. {
        return None;
    }
    let mut rest = p.clone();
    rest.options.insert("reslim".into(), seconds);
    rest.options.insert("iterlim".into(), iterations);
    let mut out = candidate(&rest, s, "highs", &OnceCell::new()).ok()?;
    if out.model_status != 1 {
        return None;
    }
    out.iterations = out.iterations.saturating_add(used);
    out.message = format!(
        "Simplex failed feasibility verification. Retried with HiGHS. {}",
        out.message
    );
    Some(out)
}

fn unproven(out: &mut Solution) {
    if out.solver == Interface::Clarabel.name() {
        crate::conic::doubt(&mut out.message, out.model_status);
    }
    out.model_status = 7;
    out.solve_status = 4;
    out.bound = None;
    out.gap = None;
}

/// Check a solver's negative verdict independently. Exact elimination
/// operates on the continuous relaxation. Its infeasibility rules out
/// integer points too. A rational ray can take integral steps after
/// multiplying by a common denominator, provided its base is integral.
fn confirm_negative(
    p: &Problem,
    s: &Solve,
    claim: u8,
    start: crate::clock::Instant,
    rate: &Rate,
) -> bool {
    use crate::proof::exact_lp::{self, Verdict};
    if claim == 3 && rate.get_or_init(|| ray::rate(p, s)).is_some() {
        return true;
    }
    let Some(certificate) = Certificate::new(p, s.maximize, 0.) else {
        return false;
    };
    if claim != 3
        && (tree::infeasible(p, s, deadline(p, start).until).is_some() || certificate.infeasible())
    {
        return true;
    }
    if !small_problem(p) {
        return false;
    }
    let started = crate::clock::Instant::now();
    let seconds = p.options.get("reslim").copied().unwrap_or(60.).min(20.);
    if let Some(result) = exact_lp::solve(p, s.maximize, seconds) {
        match result.verdict {
            Verdict::Infeasible => return claim != 3,
            Verdict::Unbounded { base, .. } => {
                if base.len() == p.cols.len()
                    && p.cols
                        .iter()
                        .zip(base)
                        .all(|(v, x)| !v.integer || x.is_integer())
                {
                    return claim == 3;
                }
            }
            Verdict::Optimal { .. } if claim == 3 => return false,
            _ => (),
        }
    }
    let left = seconds - started.elapsed().as_secs_f64();
    if left <= 0. || !p.cols.iter().any(|v| v.integer) {
        return false;
    }
    let mut check = p.clone();
    check.options.insert("reslim".into(), left);
    branch::solve(&check, s).is_ok_and(|out| out.model_status == claim)
}

/// A verified candidate, and whether its value is settled. If not, it may
/// stand only if a recheck finds another point.
fn external(p: &Problem, s: &Solve, interface: Interface, rate: &Rate) -> Result<(Solution, bool)> {
    let start = crate::clock::Instant::now();
    let mut out = raw(p, s, interface)?;
    if matches!(out.model_status, 3 | 4 | 10)
        && (crate::proof::changed(p, &[])?
            || !confirm_negative(p, s, out.model_status, start, rate))
    {
        unproven(&mut out);
    }
    if out.model_status != 1 {
        return Ok((out, true));
    }
    let gap = |why: &str| Diagnostic::gap(s.line, why);
    let z = out.objective.ok_or_else(|| gap("missing objective"))?;
    let certificate = if interface == Interface::Clarabel {
        Certificate::scaled
    } else {
        Certificate::new
    };
    let proof = certificate(p, s.maximize, z)
        .ok_or_else(|| gap("cannot reconstruct optimality certificate"))?;
    let confirmed = if p.cols.iter().any(|v| v.integer) {
        proof.mip(
            p,
            &mut out,
            |fixed| {
                let mut lp = p.clone();
                for (j, v) in lp.cols.iter_mut().enumerate() {
                    if v.integer
                        && let Some(x) = fixed
                    {
                        let val = x.get(j)?.round().to_f64()?;
                        v.lo = val;
                        v.up = val;
                    }
                    v.integer = false;
                }
                let mut candidate = raw(&lp, s, interface).ok()?;
                if candidate.model_status != 1 {
                    return None;
                }
                Certificate::new(&lp, s.maximize, candidate.objective?)?.lp(&lp, &mut candidate)
            },
            |proof, goal| {
                let goal = proof
                    .next_below(goal)
                    .map_or_else(|| tree::Goal::Reach(goal.clone()), tree::Goal::Exceed);
                match tree::search(p, s, &goal, &deadline(p, start)) {
                    tree::Outcome::Proven => Some(true),
                    tree::Outcome::Open => Some(false),
                    tree::Outcome::Failed => None,
                }
            },
            |exact, seconds| {
                let mut check = p.clone();
                if exact {
                    check.options.insert("optca".into(), 0.);
                    check.options.insert("optcr".into(), 0.);
                }
                if seconds <= 0. {
                    return None;
                }
                check.options.insert("reslim".into(), seconds);
                branch::solve(&check, s).ok()
            },
        )
    } else {
        proof.lp(p, &mut out).map(|_| true)
    };
    if confirmed.is_none() {
        unproven(&mut out);
    }
    Ok((out, confirmed.unwrap_or(true)))
}

/// The objective is rounding noise only below 1e-12 of `unit`.
fn restore_primal(values: &[f64], scales: &scaling::Scales, unit: f64) -> Vec<f64> {
    let mut x: Vec<_> = values
        .iter()
        .zip(&scales.cols)
        .enumerate()
        .map(|(j, (&x, &scale))| clean(x, if j == 0 { 1e-12 * unit } else { 1e-12 }) / scale)
        .collect();
    if let Some(z) = x.first_mut() {
        *z += scales.shift.map_or(0.0, |(_, shift)| shift);
    }
    x
}

/// The model in the units of the solver.
fn scaled(
    p: &Problem,
    s: &Solve,
    interface: Interface,
    bounds: &[(f64, f64)],
    scales: &scaling::Scales,
    rows: &[(usize, f64)],
) -> Result<Linear> {
    let gap = |why: &str| Diagnostic::gap(s.line, why);
    let sign = interface.objective_sign(s.maximize);
    let mut lp = Linear {
        maximize: s.maximize && interface == Interface::Highs,
        starts: vec![0],
        ..Linear::default()
    };
    for (j, v) in p.cols.iter().enumerate() {
        let cs = scales.cols[j];
        lp.cost.push(if j == 0 { sign / cs } else { 0.0 });
        lp.lower.push(bounds[j].0 * cs);
        lp.upper.push(bounds[j].1 * cs);
        lp.integer.push(i32::from(v.integer));
    }
    for &(i, direction) in rows {
        let row = &p.rows[i];
        let rs = scales.rows[i];
        let (lo, up) = if scales.shift.is_some_and(|(r, _)| i == r) {
            (0.0, 0.0)
        } else {
            row.bounds()
        };
        let (lo, up) = if direction < 0. { (-up, -lo) } else { (lo, up) };
        lp.row_lower.push(lo / rs);
        lp.row_upper.push(up / rs);
        let a = row
            .affine
            .as_ref()
            .ok_or_else(|| gap("nonlinear equation in a linear model"))?;
        for (&j, &x) in &a.terms {
            let value = direction * x / (rs * scales.cols[j]);
            lp.indices.push(j as i32);
            lp.values.push(value);
        }
        lp.starts
            .push(i32::try_from(lp.indices.len()).map_err(|_| gap("too many LP coefficients"))?);
    }
    Ok(lp)
}

pub(crate) fn raw(p: &Problem, s: &Solve, interface: Interface) -> Result<Solution> {
    if interface == Interface::Clarabel {
        let mut out = crate::conic::linear(p, s)?;
        if !out.primal.is_empty() {
            activity(p, s, &mut out)?;
        }
        return Ok(out);
    }
    let gap = |why: &str| Diagnostic::gap(s.line, why);
    let integer = p.cols.iter().any(|v| v.integer);
    if p.cols.is_empty() {
        return Err(gap("no objective column"));
    }
    let mut bounds = Vec::with_capacity(p.cols.len());
    for v in &p.cols {
        let (mut lo, mut up) = (v.lo, v.up);
        if v.integer {
            lo = (lo - 1e-9).ceil();
            up = (up + 1e-9).floor();
        }
        if lo > up + 1e-9 {
            return Ok(Solution {
                solver: interface.name().into(),
                model_status: if integer { 10 } else { 4 },
                solve_status: 1,
                ..Default::default()
            });
        }
        if lo > up {
            lo = lo * 0.5 + up * 0.5;
            up = lo;
        }
        bounds.push((lo, up));
    }
    let Some(scales) = interface.scales(p, &bounds, integer) else {
        return Ok(Solution {
            solver: interface.name().into(),
            model_status: 12,
            solve_status: 4,
            ..Default::default()
        });
    };
    let sign = interface.objective_sign(s.maximize);
    let rows = interface.rows(p, integer);
    let lp = scaled(p, s, interface, &bounds, &scales, &rows)?;
    let c = interface.run(p, integer, &lp, &scales).map_err(|why| {
        if opengams_native::HAS_HIGHS {
            gap(why)
        } else {
            Diagnostic::missing(s.line, why)
        }
    })?;
    let (model_status, solve_status) =
        interface.status(c.status, integer, !c.primal.is_empty(), c.gap);
    let shift = scales.shift.map_or(0.0, |(_, x)| x);
    // scipy.optimize only publishes the MIP statistics when milp
    // returns a solution vector. Native HiGHS may still count nodes.
    let stats = interface != Interface::Scipy || !c.primal.is_empty();
    let mut out = Solution {
        solver: interface.name().into(),
        solve_status,
        model_status,
        iterations: if integer && interface == Interface::Scipy {
            0
        } else {
            c.iterations
        },
        nodes: if stats { c.nodes.max(0) } else { 0 },
        // HiGHS calls its limit on nodes kSolutionLimit.
        node_limit: integer && c.status == 16,
        bound: c.bound.filter(|_| stats).map(|v| sign * v + shift),
        gap: c.gap.filter(|_| stats),
        ..Default::default()
    };
    if !matches!(model_status, 1 | 7 | 8)
        || model_status == 7 && (interface == Interface::Scipy || c.primal.is_empty())
    {
        return Ok(out);
    }
    if c.primal.len() != p.cols.len() {
        return Err(gap("HiGHS returned no primal solution"));
    }
    let unit = crate::proof::certificate::tiny_cost(p).unwrap_or(1.);
    out.primal = restore_primal(&c.primal, &scales, unit);
    let z = out.primal[0];
    out.objective = Some(z);
    if !integer && model_status == 1 {
        out.reduced = c
            .reduced
            .iter()
            .zip(&scales.cols)
            .zip(&bounds)
            .map(|((&v, &k), &(lo, up))| {
                // linprog exposes the sum of the two bound marginals.
                // A free column has neither, even with a nonzero residual.
                if interface == Interface::Scipy && !lo.is_finite() && !up.is_finite() {
                    0.
                } else {
                    clean(sign * v, 1e-10 * unit) * k
                }
            })
            .collect();
        out.duals = vec![0.; p.rows.len()];
        if c.duals.len() != rows.len() {
            return Err(gap("incomplete LP multipliers"));
        }
        for (&(i, direction), v) in rows.iter().zip(c.duals) {
            if p.rows[i].sense != "n" {
                out.duals[i] = clean(sign * direction * v, 1e-11 * unit) / scales.rows[i];
            }
        }
    }
    activity(p, s, &mut out)?;
    Ok(out)
}

/// Add the levels of the rows, and doubt a claim about another model.
fn activity(p: &Problem, s: &Solve, out: &mut Solution) -> Result<()> {
    let gap = |why: &str| Diagnostic::gap(s.line, why);
    for r in &p.rows {
        let a = r
            .affine
            .as_ref()
            .ok_or_else(|| gap("missing LP activity"))?;
        let mut sum = 0.0;
        let mut largest = 0.0_f64;
        for (&j, &value) in &a.terms {
            let term = value * out.primal[j];
            sum += term;
            largest = largest.max(term.abs());
        }
        if !sum.is_finite() {
            return Err(gap("nonfinite LP activity"));
        }
        out.levels.push(clean(sum, 1e-14 * largest) + 0.0);
    }
    if matches!(out.model_status, 1 | 8) && crate::proof::changed(p, &out.primal)? {
        unproven(out);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};
    #[test]
    fn a_tiny_offset_can_decide_a_whole_unit_of_objective() {
        if !opengams_native::precise::available() {
            return;
        }
        for (domain, kind) in [("positive", "lp"), ("binary", "mip")] {
            let out = run(&Job {
                source: format!(
                    "{domain} variable x; positive variable y; variable z;
                    equations f,g; f..z=e=x;
                    g..sqrt(2)*sqrt(2)-2-1e-16+1e-16*x+y=l=0;
                    x.up=1; model m/all/; solve m using {kind} maximizing z;"
                ),
                ..Job::default()
            });
            let s = &out["solves"][0];
            assert!(
                s["solve_status"] == 4 || s["model_status"] == 1 && s["objective"] == 1.,
                "{out}"
            );
        }
    }

    /// The status, value and prices of one solve.
    fn lp(solver: &str, rows: &str) -> Value {
        let mut out = run(&Job {
            source: format!(
                "option lp={solver}; positive variables x, y, w; variables z, q;
                 equations o, o2, c; {rows}"
            ),
            ..Job::default()
        });
        out["solves"][0].take()
    }

    fn confirmed(s: &Value) -> bool {
        s["model_status"] == 1 && s["solve_status"] == 1
    }

    #[test]
    fn a_tiny_cost_is_confirmed_only_at_the_minimum() {
        // The minimum of a x + b y with x + y >= demand is the lower cost
        // times the demand. Every form states the same model.
        let mut seed = 232_u64;
        let mut draw = |n: u64| {
            seed = seed.wrapping_mul(6_364_136_223_846_793_005).wrapping_add(1);
            (seed >> 33) % n
        };
        for case in 0..60 {
            let power = 4 + draw(10);
            let [a, b] = [1 + draw(9), 1 + draw(9)];
            let demand = [1, 3, 10][draw(3) as usize];
            let costs = format!("{a}e-{power}*x + {b}e-{power}*y");
            let (declared, rows) = match case % 4 {
                0 => ("o, c", format!("o.. z =e= {costs};")),
                1 => ("o, o2, c", format!("o.. z =e= q; o2.. q =e= {costs};")),
                2 => ("o, c", format!("o.. z =g= {costs};")),
                _ => ("o, c", format!("o.. z =e= {costs} + w;")),
            };
            let source = format!(
                "{rows} c.. x + y =g= {demand}; model m /{declared}/; solve m using lp min z;"
            );
            let best = (a.min(b) * demand) as f64 / 10f64.powi(power as i32);
            for solver in ["simplex", "highs", "clarabel"] {
                if solver == "highs" && !opengams_native::HAS_HIGHS {
                    continue;
                }
                let s = lp(solver, &source);
                if solver == "simplex" {
                    assert!(confirmed(&s), "{source} {s}");
                }
                if confirmed(&s) {
                    let z = s["objective"].as_f64().unwrap();
                    assert!((z - best).abs() <= 1e-6 * best, "{solver} {source} {s}");
                }
            }
        }
    }

    #[test]
    fn a_small_price_next_to_a_large_coefficient_is_kept() {
        for solver in ["simplex", "highs", "clarabel"] {
            if solver == "highs" && !opengams_native::HAS_HIGHS {
                continue;
            }
            for c in ["1e11*x =e= 1e11", "1e11*x =g= 1e11"] {
                let s = lp(
                    solver,
                    &format!("o.. z =e= 1e-4*x; c.. {c}; model m /o, c/; solve m using lp min z;"),
                );
                assert!(confirmed(&s), "{solver} {s}");
                let price = s["duals"][1].as_f64().unwrap();
                assert!((price - 1e-15).abs() <= 1e-21, "{solver} {s}");
                assert_eq!(s["reduced_costs"][1], 0., "{solver} {s}");
            }
        }
    }

    #[test]
    fn a_recession_direction_must_fit_the_original_cone() {
        if !opengams_native::precise::available() {
            return;
        }
        for solver in ["simplex", "highs"] {
            if solver == "highs" && !opengams_native::HAS_HIGHS {
                continue;
            }
            // The collected slope coincides with the larger number,
            // but the written upper slope is two. Only the zero point
            // satisfies both inequalities in the first case.
            for (slope, status) in [("2.0000000000000004", 4), ("1.5", 1)] {
                let out = run(&Job {
                    source: format!(
                        "positive variables x,y; variable z;
                        equations f,g,h; f.. z=e=x; g.. y=l=sqrt(2)*sqrt(2)*x;
                        h.. y=g={slope}*x; model m/all/; option lp={solver};
                        solve m using lp maximizing z;"
                    ),
                    ..Job::default()
                });
                let s = &out["solves"][0];
                assert_eq!(s["solve_status"], status, "{out}");
                assert_eq!(s["model_status"] == 3, status == 1, "{out}");
            }
        }
    }

    #[test]
    fn a_cancelled_coefficient_cannot_certify_the_wrong_endpoint() {
        if !opengams_native::precise::available() {
            return;
        }
        // The exact coefficient is negative, so x=1, y=0 is feasible.
        // The rounded product is slightly greater than two and excludes
        // that endpoint even though the row error is less than 1e-15.
        for (domain, kind, solver) in [
            ("positive", "lp", "simplex"),
            ("binary", "mip", "bnb"),
            ("positive", "lp", "highs"),
            ("binary", "mip", "highs"),
        ] {
            if solver == "highs" && !opengams_native::HAS_HIGHS {
                continue;
            }
            let out = run(&Job {
                source: format!(
                    "{domain} variable x; positive variable y; variable z;
                    equations f,g; f..z=e=x; g..(sqrt(2)*sqrt(2)-2-1e-16)*x+y=l=0;
                    x.up=1; model m/all/; option {kind}={solver};
                    solve m using {kind} maximizing z;"
                ),
                ..Job::default()
            });
            let s = &out["solves"][0];
            assert_eq!(s["solve_status"], 4, "{out}");
            assert!(!matches!(s["model_status"].as_u64(), Some(1 | 8)), "{out}");
        }
    }

    #[test]
    fn a_numerical_stop_does_not_certify_the_rounded_incumbent() {
        if !opengams_native::HAS_HIGHS || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: "variables x,y,z; x.lo=-1e12; x.up=1e12; y.lo=-1e12; y.up=1e12;
                binary variable b; equations obj,e;
                obj.. z=e=b+1000*x-1000.0000000001*y; e..x=e=y;
                model m/all/; option mip=highs; solve m using mip min z;"
                .into(),
            ..Default::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["solver"], "highs", "{out}");
        if r["model_status"] == 1 {
            // A solver able to settle the tiny slope must use the far bound.
            assert!(r["objective"].as_f64().is_some_and(|v| v < -99.), "{r}");
        } else {
            assert_eq!(r["model_status"], 6, "{r}");
            assert_eq!(r["solve_status"], 4, "{r}");
        }
    }
    #[test]
    fn irrational_coefficients_are_checked_before_accepting_a_basis() {
        if !opengams_native::precise::available() {
            return;
        }
        for (expr, status) in [
            ("sqrt(2)*x-sqrt(2)*y", 1),
            ("arctan2(-1,-1)", 1),
            ("tanh((1e16+1)-1e16)", 6),
            ("sin((1e16+1)-1e16)*x", 7),
        ] {
            let source = format!(
                "variables x,y,z; equations o,e; o..z=e={expr}; e..x=e=y;model m/all/; option lp=simplex; solve m using lp min z;"
            );
            let out = run(&Job {
                source,
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], status, "{expr} {out}");
        }
    }

    fn claims(source: &str) -> (Value, Value) {
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let r = &out["solves"][0];
        (r["model_status"].clone(), r["objective"].clone())
    }

    #[test]
    fn rounding_in_a_long_sum_does_not_open_a_proof() {
        if !opengams_native::precise::available() {
            return;
        }
        // The terms add up to 1e4 and cancel at the optimum, x(i)=i.
        let row = "10*x(i)+sum(j,sqrt(ord(i)+ord(j))/10*x(j))";
        let rest = "10*ord(i)+sum(j,sqrt(ord(i)+ord(j))/10*ord(j))";
        let source = format!(
            "set i/1*30/; alias(i,j); variables x(i),z; equations o,e(i);
             e(i)..{row}=g={rest}; o..z=e=sum(i,{row})-sum(i,{rest});
             model m/all/; option lp=simplex; solve m using lp min z;"
        );
        let (status, objective) = claims(&source);
        assert_eq!(status, 1);
        assert!(objective.as_f64().is_some_and(|z| z.abs() < 1e-9));
    }

    #[test]
    fn an_unbounded_model_says_how_fast_it_improves() {
        for (cost, rate) in [("1000*x-1000.0000000001*y", "1e-10"), ("(x+y)/4", "0.5")] {
            let source = format!(
                "variables x,y,z; equations o,e; o..z=e={cost}; e..x=e=y; model m/all/;
                 solve m using lp min z;"
            );
            let out = run(&Job {
                source,
                options: crate::Options {
                    output: crate::Output::Detailed,
                    ..Default::default()
                },
            });
            let message = out["solves"][0]["report"]["message"].as_str().unwrap();
            let start = format!("Model is unbounded: the objective improves by {rate} for each");
            assert!(message.starts_with(&start), "{message}");
        }
    }
    #[test]
    fn a_ray_may_change_an_equality_with_rational_coefficients() {
        if !opengams_native::precise::available() {
            return;
        }
        for (cost, limit, status) in [
            ("c(t)=e=3*x(t)-2*x(t-1)", "", 3),
            ("c(t)=e=0.1*x(t)+7/3", "", 3),
            ("c(t)=e=0.1*x(t)+7/3", "c.up(t)=9;", 1),
            ("c(t)=e=0.1*x(t)+7/3", "x.up(t)=9;", 1),
            // Without a point that meets the equalities there is no ray.
            ("c(t)=e=x(t)-1/3", "c.lo(t)=1; c.up(t)=0.5;", 4),
            ("c(t)=e=sqrt(2)*x(t)", "", 6),
        ] {
            let source = format!(
                "set t/1*4/; positive variable x(t); variables z,c(t);
                 equations o,e(t),f(t); o..z=e=sum(t,exp(-0.05*ord(t))*c(t));
                 e(t)..{cost}; f(t)..x(t)=g=ord(t)/3; {limit}
                 model m/all/; option lp=simplex; solve m using lp max z;"
            );
            assert_eq!(claims(&source).0, status, "{cost} {limit}");
        }
    }

    #[test]
    fn an_integer_ray_needs_a_base_even_when_no_slack_is_possible() {
        if !opengams_native::HAS_HIGHS || !opengams_native::precise::available() {
            return;
        }
        for (rhs, feasible) in [(6, true), (7, false)] {
            let source = format!(
                "set i /1*260/; positive variable x(i); integer variable k; variable z;
                 equations e,f,o; e..2*k=g={rhs}; f..2*k=l={rhs};
                 o..z=e=sum(i,x(i)); model m/all/; solve m using mip max z;"
            );
            let status = claims(&source).0;
            assert_eq!(status == 3, feasible, "{source} {status}");
        }
    }

    #[test]
    fn a_large_model_is_unbounded_if_a_direction_and_a_point_are_proven() {
        if !opengams_native::precise::available() {
            return;
        }
        // Above 250 columns only the direction can prove it.
        for (rows, status) in [
            // The equations do not hold at 0.
            ("b(t)..x(t)=e=5+s(t); c..k=l=9", 3),
            // One row cannot improve, but others are not limited.
            ("b(t)..s(t)=g=x(t)-7/3; c..sum(t,x(t))=l=5", 3),
            // Two rows stand still, without room for the point.
            ("b(t)..x(t)-s(t)=l=1/3; c..sum(t,x(t)-s(t))=g=100", 3),
            // The integers need a point of their own.
            ("b(t)..x(t)+k=e=2.5+s(t); c..k=g=1.5", 3),
            // Each has the same direction, but no point.
            ("b(t)..x(t)-s(t)=l=1/3; c..sum(t,x(t)-s(t))=g=100.001", 4),
            ("b(t)..x(t)=e=5+s(t); c..sum(t,x(t)-s(t))=l=1499", 4),
            // The largest gain is 0.
            ("b(t)..x(t)+s(t)=l=5; c..k=l=9", 1),
        ] {
            let kind = if rows.contains("k=g=1.5") {
                "mip"
            } else {
                "lp"
            };
            let source = format!(
                "set t/1*300/; positive variables x(t),s(t); variable z; {} variable k; k.up=20;
                 equations b(t),c,o; {rows}; o..z=e=sum(t,x(t)+s(t));
                 model m/all/; solve m using {kind} max z;",
                if kind == "mip" { "integer" } else { "positive" }
            );
            assert_eq!(claims(&source).0, status, "{rows}");
        }
    }

    #[test]
    fn a_small_clear_margin_is_not_taken_for_rounding() {
        if !opengams_native::precise::available() {
            return;
        }
        // With x3 rising, the second row can improve by 1e-8 only.
        for (last, open) in [("0.9999999", true), ("1", false)] {
            let source = format!(
                "variables x1,x2,x3,z; equations a,b,o; a..-x1-x2=l=5;
                 b..sqrt(2)*(3*x1+2*x2+x3)=g=-5*sqrt(2); o..z=e=3*x1+2*x2+{last}*x3;
                 model m/all/; solve m using lp min z;"
            );
            assert_eq!(claims(&source).0 == 3, open, "{last}");
        }
    }

    #[test]
    fn a_tie_does_not_depend_on_the_rounding_of_a_literal() {
        if !opengams_native::precise::available() {
            return;
        }
        // The objective is a multiple of the equality, except for a slope
        // of -1e-13 along x: unbounded, but far below any tolerance.
        let slope = "variables w,z; positive variables x,v; equations o,e;
             o..z=e=1e5*sqrt(3)*(-1.0000001)*w+(1e5*sqrt(3)*(-0.7)-1e-13)*x
                 +(1e5*sqrt(3)*(-0.1)+1)*v;
             e..(-1.0000001)*w+(-0.7)*x+(-0.1)*v=e=1/3;
             model m/all/; solve m using lp min z;";
        assert_ne!(claims(slope).0, 1);
        // Feasible for a very large x only, so not infeasible.
        let row = "variables w,z; positive variable x; equations o,e,f; o..z=e=0*w;
             e..0.001*w+6*x=e=2; f..log(3)*0.001*w+(log(3)*6+1e-18)*x=g=log(3)*2+1e-2;
             model m/all/; solve m using lp min z;";
        assert_ne!(claims(row).0, 4);
        // Only the constant is irrational. The slopes remain exact.
        let ray = "variables w,z; positive variable x; equations o,e,f; w.up=1;
             o..z=e=-1e-9*w; e..-0.7*w-3*x=e=1/3; f..1*(-0.7)*w+1*(-3)*x=l=log(3);
             model m/all/; solve m using lp max z;";
        assert_eq!(claims(ray).0, 3);
        // An exact coefficient need not be a float: a relaxed row has to
        // contain it. Unbounded along w = 3*x/1000, by 1e-17 per unit of x.
        let third = "variables z; positive variables w,x; equations o,e,f; w.lo=0.3;
             o..z=e=w; e..1000*w-3*x=e=1/3; f..1*(1000)*w+(1*(-3)+1e-17)*x=g=sqrt(3);
             model m/all/; solve m using lp max z;";
        assert_ne!(claims(third).0, 4);
    }

    #[test]
    fn an_input_output_model_without_a_limit_is_unbounded_in_good_time() {
        // A direction with most net outputs at zero leaves a dense system,
        // and exact fractions took twice the time limit for it.
        let started = std::time::Instant::now();
        let source = "set i/1*150/; alias(i,j); parameter a(i,j); option seed=5, reslim=30;
             a(i,j)=uniform(0,0.9/card(i)); positive variables x(i),y(i); variable z;
             equations o,b(i),l; o.. z=e=sum(i,y(i)); l.. sum(i,x(i))=g=1;
             b(i).. x(i)-sum(j,a(i,j)*x(j))=e=y(i); model m/all/; solve m using lp max z;";
        let out = crate::run(&crate::Job {
            source: source.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 3, "{out}");
        assert!(started.elapsed().as_secs() < 25);
    }

    #[test]
    fn a_large_level_cannot_hide_that_rows_contradict_each_other() {
        if !opengams_native::precise::available() {
            return;
        }
        // At 1e16 the tolerance hides the contradiction. A large number in
        // a row that has nothing to do with it does not explain the level.
        for miss in ["1", "1e-5"] {
            for other in ["w=e=1", "w=e=1e9"] {
                for (kind, integer) in [("lp", ""), ("mip", "+n")] {
                    let source = format!(
                        "variables z,w,x,y; integer variable n; equations o,e,f,g;
                         o..z=e=0*x{integer}; e..0.7*x-0.3*y=e=0; g..{other};
                         f..sqrt(3)*0.7*x-sqrt(3)*0.3*y=g={miss};
                         model m/all/; solve m using {kind} min z;"
                    );
                    let status = claims(&source).0;
                    assert!(status != 1 && status != 8, "{source} {status}");
                }
            }
        }
        // Bounds of 1e6 are enough for a contradiction of 1e-4.
        let rational = "variables z,x,y; integer variable n; n.up=1e9; equations o,e,f;
             x.lo=-1e6; x.up=1e6; y.lo=-1e6; y.up=1e6; o..z=e=n;
             e..0.7*x-0.3*y+n=e=0; f..0.7*x-0.3*y+n=g=1e-4;
             model m/all/; solve m using mip min z;";
        let status = claims(rational).0;
        assert!(status != 1 && status != 8, "{status}");
        // The slope of 1.1e-15 that decides is only known to one digit. The
        // optimum is 1.8e14, not the 8e14 that the tolerance allows.
        let slope = "variables z,x; positive variable y; equations o,e,f; o..z=e=0.23*x+y;
             e..-2.78*x-0.4*y=g=11.9;
             f..(sqrt(3)*(-2.78)-1.1e-15)*x-sqrt(3)*0.4*y=l=sqrt(3)*11.9+0.029;
             model m/all/; solve m using lp max z;";
        assert_ne!(claims(slope).0, 1);
        // Large levels that the coefficients determine keep their verdict.
        for source in [
            "positive variables x,y; variable z; equations o,e; o..z=e=x+2*y;
             e..sqrt(2)*x+y=g=3e12; model m/all/; solve m using lp min z;",
            "positive variables x,y; variable z; equations o,e; o..z=e=x+2*y;
             e..1e-10*sqrt(2)*x+1e-10*y=g=5; model m/all/; solve m using lp min z;",
            "set t/1*100/; positive variables k(t); variable z; equations o,e(t);
             o..z=e=sum(t$(ord(t)=card(t)),k(t)); e(t)..k(t)=e=k(t-1)*exp(0.2)+1$(ord(t)=1);
             model m/all/; solve m using lp min z;",
            "set t/1*100/; positive variables k(t),i(t),c(t); variable z; equations o,a(t),b(t);
             o..z=e=sum(t$(ord(t)=card(t)),k(t)); b(t)..i(t)-c(t)=g=-1;
             a(t)..k(t)=e=k(t-1)*exp(0.3)+100$(ord(t)=1)+i(t)-c(t);
             model m/all/; solve m using lp min z;",
            "variables x,y,z; equations o,e,f; o..z=e=x; e..0.7*x-0.3*y=e=0;
             f..0.7*x-0.29999999999999*y=e=1; model m/all/; solve m using lp min z;",
        ] {
            assert_eq!(claims(source).0, 1, "{source}");
        }
    }

    #[test]
    fn balances_of_large_values_keep_the_point_of_highs() {
        // Rows and columns of a table balance, so one equation repeats the
        // others. HiGHS can miss its own tolerance here and still call the
        // point optimal. Then the checks decide, and nothing is lost (12).
        let source = "set i/1*30/; alias(i,j); parameter q(i,j);
             q(i,j)=round(7e5*mod(ord(i)*7+ord(j)*3,13)/1.3+ord(i)/7,2);
             positive variables f(i,j),p(i,j),m(i,j),y(i); variable z;
             equations o,r(i),c(i),d(i,j);
             o..z=e=sum((i,j),sqrt(ord(i)+ord(j))*(p(i,j)+m(i,j)));
             r(i)..y(i)=e=sum(j,f(i,j)); c(i)..y(i)=e=sum(j,f(j,i));
             d(i,j)..f(i,j)=e=q(i,j)+p(i,j)-m(i,j);
             model s/all/; solve s using lp min z;";
        let status = claims(source).0;
        assert!(status == 1 || status == 7, "{status}");
    }

    #[test]
    fn large_levels_of_a_general_system_keep_their_optimum() {
        // The bounds of the elimination grow along such a matrix. A row that
        // repeats two others is right, and one that is off by 1 is not.
        let source = |extra: &str| {
            format!(
                "set i/1*160/; alias(i,j); option seed=3; parameter a(i,j),b(i);
                 a(i,j)$(uniform(0,1)<0.2)=round(uniform(-1,1),3); a(i,i)=a(i,i)+3;
                 b(i)=1e7*uniformint(1,50)/10; variables x(i),z; equations e(i),f,o;
                 e(i)..sum(j,a(i,j)*x(j))=e=b(i); o..z=e=sum(i,x(i));
                 f..sum(j,(a('1',j)+a('2',j))*x(j))=e=b('1')+b('2')+{extra};
                 model m/{}/; solve m using lp min z;",
                if extra.is_empty() { "e,o" } else { "all" }
            )
            .replace("+;", ";")
        };
        if !opengams_native::HAS_HIGHS {
            return;
        }
        assert_eq!(claims(&source("")).0, 1);
        assert_eq!(claims(&source("0")).0, 1);
        assert_ne!(claims(&source("1")).0, 1);
    }

    #[test]
    fn a_ray_may_start_at_any_decimal_bound() {
        if !opengams_native::precise::available() {
            return;
        }
        // The nearest float lies below 0.7 and -0.3, and above 0.1.
        for start in ["0.5", "0.7", "-0.3", "0.1"] {
            for bound in ["x.lo(t)", "w.fx"] {
                // Too many columns for the proof in exact arithmetic.
                let source = format!(
                    "set t/1*300/; positive variables x(t),y(t); variables w,z;
                     equations o,e(t); o..z=e=sum(t,x(t)-0.5*y(t))+w; w.fx=0;
                     e(t)..y(t)=g=x(t)+w; {bound}={start};
                     model m/all/; solve m using lp max z;"
                );
                assert_eq!(claims(&source).0, 3, "{bound}={start}");
            }
        }
    }

    #[test]
    fn a_failed_simplex_is_followed_by_highs() {
        if !opengams_native::HAS_HIGHS || !opengams_native::precise::available() {
            return;
        }
        // The solver sees x*1e12. Its row holds only for x near 1e-12.
        let solve = |option: &str| {
            let out = run(&Job {
                source: format!(
                    "variables x,z; x.lo=-2; x.up=2; equations e,o; o.. z=e=x; {option}
                     e.. ((1e-16+x)-1e-16)/max(1e-12,abs(1)*1e-16)=e=1; model m/all/;
                     solve m using lp min z;"
                ),
                options: crate::Options {
                    output: crate::Output::Detailed,
                    ..Default::default()
                },
            });
            out["solves"][0].clone()
        };
        let out = solve("");
        assert_eq!(out["solver"], "highs", "{out}");
        assert_eq!(out["model_status"], 1, "{out}");
        assert!((out["objective"].as_f64().unwrap() - 1e-12).abs() < 1e-20);
        let message = out["report"]["message"].as_str().unwrap();
        assert!(
            message.starts_with("Simplex failed feasibility verification. Retried with HiGHS.")
        );
        assert_eq!(solve("option lp=simplex;")["model_status"], 6);
    }

    #[test]
    fn exact_integer_search_can_disprove_a_small_gap_claim() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "integer variables x,y; variable z; x.up=1000; y.up=1000; z.lo=-1; equations o,e; o..z=e=1000*x-1000.0000000001*y; e..x=e=y; model m/all/; m.optca=1e-9;m.optcr=0;option mip=highs; solve m using mip min z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 7, "{out}");
        assert_eq!(record["solve_status"], 4);
    }

    #[test]
    fn milp_negative_claim_does_not_export_node_statistics() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "integer variable x; variable z; equations o,e; o..z=e=x; e..2*x=e=3; model m/all/; option mip=scipy; solve m using mip max z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 10, "{out}");
        assert_eq!(out["state"]["models"]["m"]["results"]["nodusd"], 0.);
    }

    #[test]
    fn linprog_restores_sense_row_order_and_signs() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "variables x,z; equations obj,lim,slack; obj..z=e=-2*x;lim..x=g=3;slack..x=l=7; model m/all/; option lp=scipy; solve m using lp max z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["solver"], "scipy", "{out}");
        assert_eq!(record["model_status"], 1, "{out}");
        assert_eq!(record["primal"], json!([-6., 3.]));
        assert_eq!(record["duals"], json!([1., -2., 0.]));
    }

    #[test]
    fn linprog_free_columns_have_no_bound_marginals() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "variables x,y,z; equations o,e; o..z=e=1000*x-1000.0000000001*y;
            e..x=e=y; model m/all/; option lp=scipy; solve m using lp min z;";
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 7, "{r}");
        assert_eq!(r["reduced_costs"], json!([0., 0., 0.]));
    }

    #[test]
    fn milp_restores_maximized_bound_and_integer_incumbent() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "integer variable x; variable z; equations o,e; o..z=e=3*x; e..2*x=l=5; model m/all/; option mip=scipy; solve m using mip max z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 1, "{out}");
        assert_eq!(record["best_bound"], 6.);
        assert_eq!(record["primal"], json!([6., 2.]));
    }

    #[test]
    fn narrow_external_ray_checks_all_rows() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "set i /1*300/; positive variables x,y; variable z; equations o,e,g(i); o..z=e=x+y; e..x-y=l=3;g(i)..x=g=-ord(i); model m/all/; option lp=highs; solve m using lp max z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 3);
    }

    #[test]
    fn external_claims_need_exact_proofs() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        for (restriction, expected) in [
            ("e..x=e=y; f..1000*x-1000.0000000001*y=e=-1;", (6, 4)),
            ("e..x=e=y; f..x=g=y+1;", (4, 1)),
            ("e..x=e=y; f..x=g=1;", (3, 1)),
        ] {
            let source = format!(
                "positive variables x,y; variable z; equations o,e,f; o..z=e=x; {restriction} model m/all/; option lp=highs; solve m using lp max z;"
            );
            let out = run(&Job {
                source,
                ..Default::default()
            });
            let record = &out["solves"][0];
            assert_eq!(record["model_status"], expected.0, "{out}");
            assert_eq!(record["solve_status"], expected.1, "{out}");
        }
    }

    #[test]
    fn an_explicit_search_rechecks_a_rounded_switch() {
        let source = "binary variable x; positive variable y; variable z; y.up=10;
            equations o,d,c; o..z=e=1000*x+y; d..y=g=5e-8; c..y=l=1e8*x;
            model m/all/; option mip=bnb; solve m using mip min z;";
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["objective"], 1000.00000005, "{r}");
    }

    #[test]
    fn large_fixed_lp_can_recover_prices_after_presolve() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "set i /1*260/; positive variables n,w(i); variables x,y,z;
            n.fx=15; equations o,a,b,e; o..z=e=4*n+24+sum(i,w(i));
            a..3*x=e=300000001; b..x-y=e=1e8; e..n+3*y=g=16;
            model m/all/; solve m using lp minimizing z;";
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 1, "{r}");
        assert_eq!(r["objective"], 84.);
        assert_eq!(r["duals"], json!([1., 0., 0., 0.]));
    }

    #[test]
    fn automatic_retry_keeps_a_verified_integer_incumbent() {
        let source = "binary variable b; variable z; equations o,e; o..z=e=b;
            e..b=g=1e-13; model m/all/; m.optca=0; m.optcr=0; solve m using mip min z;";
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["solver"], "bnb", "{r}");
        assert_eq!(r["model_status"], 8);
        assert_eq!(r["solve_status"], 4);
        assert_eq!(r["objective"], 1.);
        assert_eq!(r["best_bound"], 1e-13);
    }

    #[test]
    fn a_limit_of_no_iterations_stops_an_unbounded_model() {
        let out = run(&Job {
            source: "variable x,y,z; equation e,f; e..x=e=1; f..z=e=y; model m/all/;
                m.iterlim=0; solve m using lp min z;"
                .into(),
            ..Job::default()
        });
        let r = &out["solves"][0];
        assert_eq!(
            (&r["model_status"], &r["solve_status"]),
            (&6.into(), &2.into())
        );
    }

    #[test]
    fn strict_integer_incumbents_expose_only_outward_relaxation_bounds() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        // A limit on the nodes also stops the search for a proof. Neither
        // LP optimum is representable, and rounding to nearest is inward.
        for (sense, limit, objective, bound) in [
            ("min", "g=1", 1., 0.1f64.next_down()),
            ("max", "l=3", 0., 0.3f64.next_up()),
        ] {
            let sign = if sense == "min" { "+" } else { "-" };
            let solve = |limit_nodes: &str| {
                let source = format!(
                "set i /1*251/; positive variable w(i); integer variable n; variable z;
                 equations o,c; o..z=e=n{sign}sum(i,w(i)); c..10*n={limit};
                 model m/all/; m.optca=0; m.optcr=0; {limit_nodes} option mip=highs; solve m using mip {sense} z;"
            );
                run(&Job {
                    source,
                    ..Job::default()
                })["solves"][0]
                    .clone()
            };
            let r = solve("m.nodlim=1000;");
            assert_eq!(r["model_status"], 8, "{r}");
            assert_eq!(r["solve_status"], 1);
            assert_eq!(r["objective"], objective);
            assert_eq!(r["best_bound"], bound);
            assert_eq!(r["mip_gap"], (objective - bound).abs());
            let r = solve("");
            assert_eq!(
                (&r["model_status"], &r["objective"]),
                (&1.into(), &objective.into())
            );
        }
    }

    #[test]
    fn strict_scipy_mip_keeps_the_switch_after_column_scaling() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "binary variable x; positive variable y; variable z;
            equations o,c,d; o..z=e=1080*x+4390*y;
            c..-9490*x+0.00722*y=l=9.5; d..0.009*y=l=0.00939;
            model m/all/; m.optca=0; m.optcr=0; option mip=scipy; solve m using mip max z;";
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 1, "{r}");
        assert_eq!(r["primal"][1], 1.);
        assert!((r["primal"][2].as_f64().unwrap() - 0.00939 / 0.009).abs() < 1e-14);
    }

    #[test]
    fn strict_integer_point_precedes_objective_cutoff() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let source = "binary variable b; variable z; equations o,e; o..z=e=-b; e..b=l=0.9999999999999; model m/all/; m.optca=0; m.optcr=0; option mip=highs; solve m using mip min z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 7, "{out}");
        assert_eq!(record["solve_status"], 4, "{out}");
        assert_eq!(record["best_bound"], json!(null));
    }

    #[test]
    fn source_to_verified_results_or_explicitly_missing_backend() {
        let v=run(&Job{source:"Variable z; positive variable x; equations obj,lim; obj.. z =e= x; lim.. x=g=4; model m/all/; solve m using lp min z; display x.l;".into(),..Job::default()});
        if !opengams_native::HAS_HIGHS {
            assert_eq!(
                v["unsupported"]["message"],
                "HiGHS is unavailable in this build"
            );
            return;
        }
        assert_eq!(v["solves"][0]["primal"], json!([4.0, 4.0]), "{v}");
        assert_eq!(v["solves"][0]["duals"], json!([1.0, 1.0]));
        assert_eq!(v["state"]["displays"][0]["data"], 4.0);
        assert_eq!(v["before"]["vars"]["x"]["level"], json!([]));
    }
    #[test]
    fn rounding_out_a_unit_cannot_give_an_optimum() {
        let v=run(&Job{source:"variable x; equation e; e..x=e=(1e16+1)-1e16; model m/all/; solve m using lp min x;".into(),..Job::default()});
        if opengams_native::HAS_HIGHS {
            assert_eq!(v["solves"][0]["solve_status"], 4, "{v}");
            assert_eq!(v["solves"][0]["model_status"], 6);
        }
    }
    #[test]
    fn infeasibility_also_requires_the_written_row() {
        let v=run(&Job{source:"integer variable x; x.lo=-2;x.up=2; equation e;e..x/(1e16+1.9-1e16)=e=1.9;model m/all/;solve m using mip min x;".into(),..Job::default()});
        if opengams_native::HAS_HIGHS {
            assert_eq!(v["solves"][0]["model_status"], 6, "{v}");
        }
    }
    #[test]
    fn integer_proof_needs_a_bound() {
        let v = run(&Job {
            source:
                "integer variable x; equation e; e..2*x=l=3; model m/all/; solve m using mip max x;"
                    .into(),
            ..Job::default()
        });
        if opengams_native::HAS_HIGHS {
            assert_eq!(v["solves"][0]["best_bound"], 1.0, "{v}");
            assert_eq!(v["solves"][0]["objective"], 1.0);
        }
    }
}
