//! Model result attributes and output records. Check-only runs leave all
//! solution fields untouched while recording the generated model.
mod bounds;
mod point;
#[cfg(feature = "native")]
mod reasons;
pub(crate) mod report;
#[cfg(feature = "native")]
mod unmet;
mod written;
use crate::arithmetic::{NA, number};
use crate::ast::*;
use crate::error::{Diagnostic, Result};
use crate::fields::{LEVEL, LOWER, MARGINAL, UPPER};
use crate::generate::{Problem, Row};
use crate::runtime::Runtime;
use serde_json::{Value, json};
use std::collections::BTreeMap;

#[derive(Clone, Debug)]
pub struct LocalCheck {
    pub violation: f64,
    pub kkt: f64,
    pub complementarity: f64,
}

#[derive(Clone, Default, Debug)]
pub struct Solution {
    pub solver: String,
    /// Additional diagnostics for host-facing solve reports.
    pub message: String,
    /// Why another solver than the requested one ran.
    pub notice: String,
    /// Iterations and model status of an additional attempt.
    pub retry: Option<(i32, u8)>,
    /// A local optimum with directions of no clear curvature.
    pub degenerate: bool,
    /// The search ended at its limit on nodes, not at the time limit.
    pub node_limit: bool,
    /// The descent check ruled this point out.
    pub rejected: bool,
    /// The number of the caller's answer.
    pub asked: Option<u64>,
    /// Diagnostics at the final stationarity check, before small prices
    /// are rounded to zero for the modeling language.
    pub local_check: Option<LocalCheck>,
    /// Why nothing says that a local optimum is not a saddle point.
    pub unchecked: Option<&'static str>,
    pub model_status: u8,
    pub solve_status: u8,
    pub objective: Option<f64>,
    pub bound: Option<f64>,
    pub gap: Option<f64>,
    pub primal: Vec<f64>,
    pub reduced: Vec<f64>,
    pub levels: Vec<f64>,
    pub duals: Vec<f64>,
    pub iterations: i32,
    pub nodes: i64,
    /// The levels miss the equations by their own rounding, and only a
    /// solution with more digits beside them confirms them.
    pub refined: bool,
}

impl Solution {
    pub fn optimal(&self) -> bool {
        matches!(self.model_status, 1 | 2 | 16)
    }

    /// A local optimum of which nobody knows whether it is a saddle point.
    pub(crate) fn caution(&self) -> String {
        let why = self.unchecked.filter(|_| self.model_status == 2);
        why.map_or_else(String::new, |why| {
            format!(". It may be a saddle point: that check was not finished ({why})")
        })
    }

    pub fn checked_model() -> Self {
        Self {
            solver: "check-only".into(),
            model_status: 14,
            solve_status: 1,
            ..Self::default()
        }
    }

    /// Recompute violations at the solver's last point, including on
    /// interruption. A missing or undefined activity has no statistics.
    fn violations(&self, p: &Problem) -> Option<(f64, f64, f64)> {
        if self.primal.is_empty()
            || self.primal.len() != p.cols.len()
            || !self.primal.iter().all(|v| v.is_finite())
        {
            return None;
        }
        if matches!(self.model_status, 1 | 2 | 8 | 16) {
            return Some((0., 0., 0.));
        }
        let (mut count, mut total, mut worst) = (0., 0., 0f64);
        self.amounts(p, |amount| {
            if amount > 1e-6 {
                count += 1.;
                total += amount;
                worst = worst.max(amount);
            }
        })?;
        Some((count, total, worst))
    }

    /// How far each column is outside its bounds and each equation is off.
    /// A value of zero or less means that it holds.
    fn amounts(&self, p: &Problem, mut add: impl FnMut(f64)) -> Option<()> {
        for (v, &x) in p.cols.iter().zip(&self.primal) {
            add((v.lo - x).max(x - v.up));
        }
        for r in p.rows.iter().filter(|r| r.sense != "n") {
            let residual = r.residual(&self.primal).ok()?;
            if !residual.is_finite() {
                return None;
            }
            add(match r.sense {
                "l" => residual,
                "g" => -residual,
                _ => residual.abs(),
            });
        }
        Some(())
    }

    /// What a host shows of a solve while the program goes on. The largest
    /// violation is computed here, also for a solve that claims an optimum.
    /// A complementarity problem need not meet its equations, so it has none.
    fn summary(&self, s: &Solve, p: &Problem) -> Value {
        let complete = self.primal.len() == p.cols.len()
            && !self.primal.is_empty()
            && self.primal.iter().all(|v| v.is_finite());
        let mut worst = 0f64;
        let infeasibility = (complete && s.kind != "mcp")
            .then(|| self.amounts(p, |amount| worst = worst.max(amount)))
            .flatten()
            .map(|()| worst);
        json!({"model":s.name,"type":s.kind,"solver":self.solver,
            "model_status":self.model_status,"solve_status":self.solve_status,
            "objective":self.objective.map(number),"rows":p.rows.len(),"cols":p.cols.len(),
            "max_infeasibility":infeasibility})
    }

    /// The rows that do not hold as they are written, because their column
    /// is at a bound.
    pub(crate) fn redefined<'a>(
        &'a self,
        kind: &str,
        p: &'a Problem,
    ) -> impl Iterator<Item = &'a Row> {
        let counts = kind == "mcp" && self.optimal();
        let rows = p.rows.iter().filter(move |_| counts);
        rows.filter(|r| r.redefined(&self.reduced))
    }

    fn attrs(&self, s: &Solve, p: &Problem, iteration: f64) -> BTreeMap<String, f64> {
        let models = "lp mip rmip nlp mcp mpec rmpec cns dnlp rminlp minlp qcp miqcp rmiqcp emp";
        let proc = models
            .split_whitespace()
            .position(|k| k == s.kind)
            .map_or(0, |i| i + 1);
        let mut out = BTreeMap::new();
        for k in
            "handle domusd numdepnd numvarproj rescalc resderiv resin resout".split_whitespace()
        {
            out.insert(k.into(), 0.0);
        }
        for k in "robj sysident sysver rngbndmax rngbndmin rngmatmax rngmatmin rngrhsmax rngrhsmin"
            .split_whitespace()
        {
            out.insert(k.into(), NA);
        }
        let nl = if p.rows.iter().any(|r| r.affine.is_none()) {
            NA
        } else {
            0.0
        };
        let optimal = matches!(self.model_status, 1 | 2 | 16);
        let redefined = self.redefined(&s.kind, p).count();
        let (count, total, worst) = {
            #[cfg(feature = "native")]
            if s.kind == "mcp" && !optimal && !self.primal.is_empty() {
                crate::mcp::certificate::failures(p, &self.primal)
                    .map(|v| (v.count as f64, v.total, v.worst))
            } else {
                self.violations(p)
            }
            #[cfg(not(feature = "native"))]
            self.violations(p)
        }
        .unwrap_or((NA, NA, NA));
        let mean = if count.is_nan() {
            NA
        } else if count == 0. {
            0.
        } else {
            total / count
        };
        let mut z = self
            .objective
            .unwrap_or(if s.kind == "cns" { 0. } else { NA });
        if s.kind == "mcp"
            && self.primal.len() == p.cols.len()
            && self.reduced.len() == p.cols.len()
            && self
                .primal
                .iter()
                .chain(&self.reduced)
                .all(|x| x.is_finite())
        {
            // Clamp the residual instead of subtracting nearly equal
            // levels. A returned zero needs a confirmed solution.
            let norm = p
                .cols
                .iter()
                .zip(&self.primal)
                .zip(&self.reduced)
                .map(|((v, &x), &f)| (x - v.up).max(f.min(x - v.lo)).abs())
                .fold(0., f64::max);
            z = if norm != 0. || optimal { norm } else { NA };
        }
        let bound = self.bound.unwrap_or({
            // A local optimum of a discrete model proves no bound.
            if self.model_status == 1 && matches!(s.kind.as_str(), "mip" | "minlp" | "miqcp") {
                z
            } else {
                NA
            }
        });
        let gap = if self.primal.is_empty() {
            NA
        } else {
            (z - bound).abs()
        };
        let rel = if gap == 0.0 {
            0.0
        } else if gap.is_nan() {
            NA
        } else {
            gap / z.abs().max(bound.abs())
        };
        for (k, v) in [
            ("solvestat", self.solve_status as f64),
            ("modelstat", self.model_status as f64),
            ("objval", z),
            ("objest", bound),
            ("absgap", if gap.is_nan() { NA } else { gap }),
            ("relgap", rel),
            ("iterusd", self.iterations as f64),
            ("nodusd", self.nodes as f64),
            ("numvar", p.cols.len() as f64),
            ("numequ", p.rows.len() as f64),
            (
                "numdvar",
                p.cols.iter().filter(|v| v.integer).count() as f64,
            ),
            ("numnz", p.nonzeros() as f64),
            ("numredef", redefined as f64),
            ("numinfes", count),
            ("suminfes", total),
            ("maxinfes", worst),
            ("meaninfes", mean),
            ("numnopt", if optimal { 0.0 } else { NA }),
            (
                "marginals",
                f64::from(
                    (if self.duals.is_empty() {
                        &self.reduced
                    } else {
                        &self.duals
                    })
                    .iter()
                    .any(|&v| !crate::arithmetic::is_na(v)),
                ),
            ),
            ("line", s.line as f64),
            ("procused", proc as f64),
            (
                "linkused",
                p.options.get("solvelink").copied().unwrap_or(2.0),
            ),
            ("number", iteration),
            ("numnlnz", nl),
            ("numnlins", nl),
        ] {
            out.insert(k.into(), v);
        }
        out
    }

    pub(crate) fn record(&self, s: &Solve, p: &Problem, labels: &Labels) -> Value {
        let values = |x: &[f64]| x.iter().copied().map(number).collect::<Vec<_>>();
        let columns = p
            .cols
            .iter()
            .map(|c| json!([c.name, labels.key(&c.key)]))
            .collect::<Vec<_>>();
        let rows = p
            .rows
            .iter()
            .map(|r| json!([r.name, labels.key(&r.key)]))
            .collect::<Vec<_>>();
        let mut out = json!({"model":s.name,"line":s.line,"type":s.kind,"solver":self.solver,"solve_status":self.solve_status,"model_status":self.model_status,
            "objective":self.objective.map(number),"best_bound":self.bound.map(number),"mip_gap":self.gap.map(number),
            "columns":columns,"rows":rows,"primal":values(&self.primal),"reduced_costs":values(&self.reduced),
            "equation_levels":values(&self.levels),"duals":values(&self.duals)});
        for (name, holds) in [("degenerate", self.degenerate), ("rejected", self.rejected)] {
            if holds {
                out[name] = json!(true);
            }
        }
        let rows = p.rows.iter().enumerate();
        let open = |r: &Row| s.kind == "mcp" && self.optimal() && r.redefined(&self.reduced);
        let redefined: Vec<_> = rows.filter(|(_, r)| open(r)).map(|(i, _)| i).collect();
        if !redefined.is_empty() {
            out["redefined"] = json!(redefined);
        }
        if let Some(n) = self.asked {
            out["asked"] = json!(n);
        }
        out
    }
}
impl Solution {
    pub(crate) fn attributes(
        &self,
        s: &Solve,
        p: &Problem,
        model: &crate::model::Model,
        [generated, solved]: [f64; 2],
    ) -> BTreeMap<String, f64> {
        // An older handle may be collected after another solve has
        // already advanced the model number or replaced its handle.
        let number = model.results.get("number").copied().unwrap_or_default();
        let handle = model.results.get("handle").copied().unwrap_or_default();
        let mut attrs = self.attrs(s, p, number);
        for (attr, v) in [
            ("handle", handle),
            ("resgen", generated),
            ("resusd", solved),
            ("etsolver", solved),
            ("etsolve", generated + solved),
            ("etalg", solved),
        ] {
            attrs.insert(attr.into(), v);
        }
        attrs
    }
}

impl Runtime<'_> {
    pub(crate) fn solve_times(
        &self,
        index: usize,
        observed: [f64; 2],
        line: usize,
    ) -> Result<[f64; 2]> {
        if let Some(times) = &self.options.solve_times {
            times
                .get(index)
                .copied()
                .filter(|pair| pair.iter().all(|x| x.is_finite() && *x >= 0.))
                .ok_or_else(|| Diagnostic::gap(line, "missing or invalid solve clock reading"))
        } else if self.check_only {
            Ok([observed[0], 0.])
        } else {
            Ok(observed)
        }
    }
    fn solve_record(&self, s: &Solve, p: &Problem, result: &Solution, elapsed: f64) -> Value {
        use crate::Output;
        let output = match self.options.output {
            Output::Detailed if !self.options.keep_solves => Output::Summary,
            other => other,
        };
        match output {
            Output::Full => result.record(s, p, &self.labels),
            Output::Summary => {
                let mut report = result.report(s, p, &self.labels, elapsed);
                result.finish(&mut report);
                let link = p.options.get("solvelink").copied().unwrap_or(2.);
                if [3., 4., 6., 7.].contains(&link) {
                    report["background"] = json!(true);
                }
                report
            }
            Output::Detailed | Output::Replay => {
                let mut record = result.record(s, p, &self.labels);
                record["report"] = result.report(s, p, &self.labels, elapsed);
                if self.options.output == Output::Detailed {
                    result.finish(&mut record["report"]);
                    record["problem"] = report::problem(self, s, p);
                    record["nodes"] = json!(result.nodes);
                }
                record
            }
        }
    }

    pub fn accept(
        &mut self,
        s: &Solve,
        p: &Problem,
        result: &Solution,
        observed: [f64; 2],
        record: bool,
        sequence: f64,
    ) -> Result<()> {
        #[cfg(feature = "native")]
        let explained = self.explained(&s.kind, p, result);
        #[cfg(feature = "native")]
        let result = explained.as_ref().unwrap_or(result);
        let inside = bounds::fixed(p, result);
        let result = inside.as_ref().unwrap_or(result);
        #[cfg(feature = "native")]
        let checked = self.checked(&s.kind, p, result);
        #[cfg(feature = "native")]
        let result = checked.as_ref().unwrap_or(result);
        #[cfg(feature = "native")]
        let certified = crate::nonlinear::certify::gate(p, s, result);
        #[cfg(feature = "native")]
        let result = certified.as_ref().unwrap_or(result);
        if record && !result.notice.is_empty() {
            self.log.warn(&result.notice);
        }
        #[cfg(feature = "native")]
        if record
            && s.kind == "mcp"
            && let Some(note) = self.missed(p, result)
        {
            self.notice(format!("{}: {note}", s.name));
        }
        let times = self.solve_times(self.loads, observed, s.line)?;
        self.loads += 1;
        let model = |rt: &mut Self| -> Result<()> {
            let m = rt
                .models
                .list
                .get_mut(&s.name)
                .ok_or_else(|| Diagnostic::gap(s.line, "unknown result model"))?;
            m.results = result.attributes(s, p, m, times);
            Ok(())
        };
        let record = if record && self.options.callbacks.record {
            // As in the reference, the levels are still those of before.
            model(self)?;
            self.tell_solve(s.line, self.solve_record(s, p, result, times[1]))?;
            false
        } else {
            record
        };
        if !self.check_only {
            let mut j = 0;
            while j < p.cols.len() {
                let name = &p.cols[j].name;
                let v = self
                    .vars
                    .get_mut(name)
                    .ok_or_else(|| Diagnostic::gap(s.line, "unknown result column"))?;
                while j < p.cols.len() && p.cols[j].name == *name {
                    let col = &p.cols[j];
                    for (field, values) in [(LEVEL, &result.primal), (MARGINAL, &result.reduced)] {
                        if let Some(&x) = values.get(j) {
                            v.keep(field, col.key.clone(), x + 0.0);
                        } else if field == LEVEL {
                            v.reset_level(&col.key, col.lo, col.up);
                        } else {
                            v.reset(field, &col.key);
                        }
                    }
                    j += 1;
                }
            }
            self.set_held(p);
            let mut i = 0;
            while i < p.rows.len() {
                let name = &p.rows[i].name;
                let line = p.rows[i].line;
                let e = self
                    .eqs
                    .get_mut(name)
                    .ok_or_else(|| Diagnostic::gap(line, "unknown result row"))?;
                while i < p.rows.len() && p.rows[i].name == *name {
                    let row = &p.rows[i];
                    for (field, values) in [(LEVEL, &result.levels), (MARGINAL, &result.duals)] {
                        if let Some(&x) = values.get(i) {
                            let shift = if field == LEVEL { row.level_shift } else { 0. };
                            e.keep(field, row.key.clone(), x - shift + 0.0);
                        } else {
                            e.reset(field, &row.key);
                        }
                    }
                    let (lo, up) = row.bounds();
                    e.solve(&row.key);
                    e.keep(LOWER, row.key.clone(), lo - row.level_shift);
                    e.keep(UPPER, row.key.clone(), up - row.level_shift);
                    i += 1;
                }
            }
        }
        model(self)?;
        if !record {
            return self.save_point(s, p, sequence);
        }
        let elapsed = times[1];
        let record = self.solve_record(s, p, result, elapsed);
        if self.options.listing {
            let report = record.get("report").unwrap_or(&record);
            let (solver, message) = if self.options.reports() {
                let text = |name: &str| report[name].as_str().unwrap_or_default().to_owned();
                (text("solver_name"), text("message"))
            } else {
                (
                    result.solver.clone(),
                    crate::listing::solve::message(result),
                )
            };
            self.list_solve(s, p, result, elapsed, &solver, &message);
        }
        if let Some(progress) = &self.options.progress {
            progress.solved(&result.summary(s, p));
        }
        self.keep_solve(record);
        self.save_point(s, p, sequence)
    }

    /// A program can solve thousands of models, so only what the caller
    /// wants may stay here.
    fn keep_solve(&mut self, record: Value) {
        self.solved += 1;
        if !self.options.keep_solves {
            self.solves.clear(); // the next solve may still look at the last one
        } else if self.options.output == crate::Output::Detailed
            && let Some(recorder) = &self.options.recorder
            && recorder.solved(&record)
        {
            self.taken.extend(record["line"].as_u64());
            return;
        }
        self.solves.push(record);
    }

    pub(crate) fn kept_solves(&mut self) -> Vec<Value> {
        let kept = std::mem::take(&mut self.solves);
        if self.options.keep_solves {
            kept
        } else {
            Vec::new()
        }
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, run};
    use serde_json::json;
    #[test]
    #[cfg(feature = "native")]
    fn complementarity_objective_is_projected_and_free_prices_use_declaration_order() {
        let v=run(&Job{source:"positive variable x; x.l=3; x.up=4; equation f; f..x=g=10; model p/f.x/;p.iterlim=0;option mcp=mcp; solve p using mcp;".into(),..Default::default()});
        assert_eq!(v["state"]["models"]["p"]["results"]["objval"], 1., "{v}");
        assert!(v["solves"][0]["objective"].is_null());
        let v=run(&Job{source:"variables a,b; equations first,second; first..b=e=2; second..a=e=1; model m/all/; option mcp=mcp; solve m using mcp;".into(),..Default::default()});
        let record = &v["solves"][0];
        assert_eq!(record["columns"], json!([["b", []], ["a", []]]), "{v}");
        assert_eq!(record["duals"][0], record["primal"][1]);
        assert_eq!(record["duals"][1], record["primal"][0]);
        assert_ne!(record["duals"][0], record["duals"][1]);
    }

    #[test]
    #[cfg(feature = "native")]
    fn infeasibility_does_not_leave_the_last_objective_in_the_model() {
        let v=run(&Job{source:"variables x,z; equations cost,b; cost..z=e=2*x; b..x=g=4;model p/all/; option lp=simplex; solve p using lp min z; x.fx=1; solve p using lp min z;".into(),..Default::default()});
        assert_eq!(v["state"]["models"]["p"]["results"]["objval"], "NA", "{v}");
    }

    #[test]
    fn generation_keeps_first_use_and_drops_cancelled_columns() {
        let v=run(&Job{source:"set i /b,a/; positive variable x(i); variables y,z; equations cost,lim(i); cost..z=e=sum(i,x(i))+y-y;lim(i)..x(i)=g=ord(i); model m/all/; solve m using lp min z;".into(),
            options:Options{check_only:true,..Options::default()}});
        assert_eq!(
            v["solves"][0]["columns"],
            json!([["z", []], ["x", ["b"]], ["x", ["a"]]]),
            "{v}"
        );
        assert_eq!(v["solves"][0]["model_status"], 14);
        assert_eq!(v["state"]["models"]["m"]["results"]["numnz"], 5.0);
        assert_eq!(v["state"]["vars"], v["before"]["vars"]);
    }
}
