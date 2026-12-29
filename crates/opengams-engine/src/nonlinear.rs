//! Generate a solver problem and check its candidate in the model's own
//! units. The solver sees a flat constraint graph, never the source tape.
use crate::ast::Solve;
use crate::error::{Diagnostic, Result};
use crate::generate::{Problem, Row};
use crate::results::Solution;
use crate::tape::{Builder, Program, enclosure};
use opengams_native::nonlinear::{self as ipopt, Candidate, Options};
use std::time::Instant;

const TOL: f64 = 1e-6;

pub(crate) fn compile<'a>(
    n: usize,
    rows: impl IntoIterator<Item = &'a Row>,
    line: usize,
) -> Result<Program> {
    let mut b =
        Builder::new(n).ok_or_else(|| Diagnostic::gap(line, "nonlinear column count limit"))?;
    for r in rows {
        if let Some(a) = &r.affine {
            b.affine(a.constant, a.terms.iter().map(|(&j, &c)| (j, c)))
        } else {
            b.expression(&r.expression)
        }
        .ok_or_else(|| Diagnostic::gap(r.line, "cannot compile nonlinear residual"))?;
    }
    b.finish()
        .ok_or_else(|| Diagnostic::gap(line, "nonlinear derivative schedule limit"))
}

struct System {
    graph: Program,
    problem: ipopt::Problem,
    started: Instant,
    limit: Options,
    iterations: i32,
    line: usize,
}
impl System {
    fn new(p: &Problem, s: &Solve) -> Result<Self> {
        let rows = p.rows.iter().filter(|r| r.sense != "n");
        let graph = compile(p.cols.len(), rows.clone(), s.line)?;
        let mut problem = ipopt::Problem {
            lower: p.cols.iter().map(|v| v.lo).collect(),
            upper: p.cols.iter().map(|v| v.up).collect(),
            jacobian: graph.jacobian_pattern().to_vec(),
            hessian: graph.hessian_pattern().to_vec(),
            objective: (!s.objective.is_empty()).then_some((0, if s.maximize { -1. } else { 1. })),
            ..Default::default()
        };
        for r in rows {
            problem.row_lower.push(if r.sense == "l" {
                f64::NEG_INFINITY
            } else {
                0.
            });
            problem
                .row_upper
                .push(if r.sense == "g" { f64::INFINITY } else { 0. });
        }
        let mut limit = Options::default();
        if let Some(&v) = p.options.get("iterlim") {
            limit.iterations = v as i32;
        }
        if let Some(&v) = p.options.get("reslim") {
            limit.seconds = v;
        }
        Ok(Self {
            graph,
            problem,
            started: Instant::now(),
            limit,
            iterations: 0,
            line: s.line,
        })
    }
    fn remaining(&self) -> f64 {
        (self.limit.seconds - self.started.elapsed().as_secs_f64()).max(0.)
    }
    fn candidate(&mut self, initial: &[f64], local: bool) -> Result<Candidate> {
        let mut options = self.limit;
        options.local = local;
        loop {
            options.iterations = self.limit.iterations.saturating_sub(self.iterations).max(0);
            if local {
                options.iterations = options.iterations.min(200);
            }
            options.seconds = self.remaining();
            let c = self
                .problem
                .solve(initial, &mut self.graph, options)
                .map_err(|why| Diagnostic::gap(self.line, why))?;
            self.iterations = self.iterations.saturating_add(c.iterations);
            if c.status != 0
                || options.bound_relax == 0.
                || self.remaining() == 0.
                || self.iterations >= self.limit.iterations
            {
                return Ok(c);
            }
            if self.leak(&c)? <= self.allowed_leak(&c) {
                return Ok(c);
            }
            options.bound_relax = 0.;
        }
    }
    fn allowed_leak(&self, c: &Candidate) -> f64 {
        let obj = self
            .problem
            .objective
            .map_or(0., |(j, _)| c.primal[j].abs());
        TOL.max(obj.next_up() - obj)
    }
    fn residuals(&mut self, x: &[f64]) -> Result<Vec<f64>> {
        let mut values = vec![0.; self.graph.rows()];
        if !self.graph.constraints(x, &mut values) || values.iter().any(|v| !v.is_finite()) {
            return Err(Diagnostic::gap(self.line, "non-finite nonlinear row value"));
        }
        Ok(values)
    }
    /// Estimate the objective benefit of violating an inequality or bound.
    fn leak(&mut self, c: &Candidate) -> Result<f64> {
        let values = self.residuals(&c.primal)?;
        let mut cost = 0.;
        for (j, &x) in c.primal.iter().enumerate() {
            cost += c.lower_dual[j] * (self.problem.lower[j] - x).max(0.)
                + c.upper_dual[j] * (x - self.problem.upper[j]).max(0.);
        }
        for (i, &v) in values.iter().enumerate() {
            let (lo, up) = (self.problem.row_lower[i], self.problem.row_upper[i]);
            if lo != up {
                cost += c.multipliers[i].abs() * (lo - v).max(v - up).max(0.);
            }
        }
        if !cost.is_finite() {
            return Err(Diagnostic::gap(
                self.line,
                "non-finite nonlinear multiplier",
            ));
        }
        Ok(cost)
    }
    fn verify(&mut self, p: &Problem, c: &Candidate) -> Result<Vec<f64>> {
        let x = &c.primal;
        if x.len() != p.cols.len()
            || p.cols
                .iter()
                .zip(x)
                .any(|(v, &a)| !a.is_finite() || (v.lo - a).max(a - v.up) > TOL)
        {
            return Err(Diagnostic::gap(
                self.line,
                "nonlinear solution violates a bound",
            ));
        }
        let values = self.residuals(x)?;
        let mut jac = vec![0.; self.problem.jacobian.len()];
        if !self.graph.jacobian(x, &mut jac) || jac.iter().any(|g| !g.is_finite()) {
            return Err(Diagnostic::gap(self.line, "undefined solution derivative"));
        }
        let mut norms = vec![0f64; values.len()];
        let mut sizes = vec![0f64; values.len()];
        for (&[i, j], &g) in self.problem.jacobian.iter().zip(&jac) {
            let i = i as usize;
            norms[i] = norms[i].max(g.abs());
            sizes[i] = sizes[i].max(x[j as usize].abs());
        }
        let folded = self.graph.enclosures(x).ok_or_else(|| {
            Diagnostic::gap(self.line, "cannot enclose collected nonlinear residuals")
        })?;
        let mut levels = Vec::with_capacity(p.rows.len());
        let mut i = 0;
        for r in &p.rows {
            let original = enclosure::original(&r.expression, x).ok_or_else(|| {
                Diagnostic::gap(r.line, "cannot enclose original nonlinear residual")
            })?;
            if r.sense == "n" {
                let mut free = compile(x.len(), [r], r.line)?;
                let mut v = [0.];
                if !free.constraints(x, &mut v) || !v[0].is_finite() || free.enclosures(x).is_none()
                {
                    return Err(Diagnostic::gap(r.line, "undefined free row"));
                }
                levels.push(v[0] + r.rhs);
                continue;
            }
            let mut tol = TOL;
            if norms[i] > 0. && norms[i] < 1. {
                let unit = if self.problem.objective.is_none() {
                    TOL.max(1e-9 * sizes[i])
                } else {
                    TOL
                };
                tol = tol.min(norms[i] * unit);
            }
            let holds = |[lo, hi]: [f64; 2]| {
                (r.sense == "l" || lo >= -tol) && (r.sense == "g" || hi <= tol)
            };
            if !holds(original) {
                return Err(Diagnostic::gap(
                    r.line,
                    "original equation does not certify the nonlinear point",
                ));
            }
            if !holds(folded[i]) || !holds([values[i]; 2]) {
                return Err(Diagnostic::gap(
                    r.line,
                    "collected equation does not certify the nonlinear point",
                ));
            }
            levels.push(values[i] + r.rhs);
            i += 1;
        }
        if levels.iter().any(|v| !v.is_finite()) {
            return Err(Diagnostic::gap(self.line, "non-finite equation level"));
        }
        Ok(levels)
    }
}

pub fn solve(p: &Problem, s: &Solve) -> Result<Solution> {
    if !ipopt::available() {
        return Err(Diagnostic::gap(
            s.line,
            "IPOPT unavailable: set OPENGAMS_IPOPT_LIB",
        ));
    }
    if !opengams_native::precise::available() {
        return Err(Diagnostic::gap(
            s.line,
            "nonlinear verification needs system MPFR",
        ));
    }
    let mut system = System::new(p, s)?;
    let start = p.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
    let c = system.candidate(&start, false)?;
    if !matches!(c.status, 0 | 1 | 6) {
        return Err(Diagnostic::gap(
            s.line,
            format!("unconfirmed IPOPT status {}", c.status),
        ));
    }
    let levels = system.verify(p, &c)?;
    Ok(Solution {
        solver: "ipopt",
        model_status: 16,
        solve_status: 1,
        primal: c.primal,
        levels,
        iterations: system.iterations,
        ..Default::default()
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, run};
    #[test]
    fn square_solution_requires_the_written_equation() {
        if !ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        for (rhs, ok) in [("4", true), ("4+((1e16+1)-1e16)", false)] {
            let job = Job {
                source: format!(
                    "variable x; x.l=1; equation e; e.. sqr(x)=e={rhs}; model m/all/; solve m using cns;"
                ),
                ..Default::default()
            };
            let out = run(&job);
            if ok {
                let r = &out["solves"][0];
                assert_eq!(r["model_status"], 16, "{out}");
                assert!((r["primal"][0].as_f64().unwrap() - 2.).abs() < 1e-9);
                assert!((r["equation_levels"][0].as_f64().unwrap() - 4.).abs() < 1e-9);
                assert!(r["duals"].as_array().unwrap().is_empty());
                assert_eq!(out["state"]["models"]["m"]["results"]["numnopt"], 0.);
            } else {
                assert!(
                    out["unsupported"]["message"]
                        .as_str()
                        .is_some_and(|s| s.contains("original equation")),
                    "{out}"
                );
            }
        }
    }
}
