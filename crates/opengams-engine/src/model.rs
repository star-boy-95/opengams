//! Model lists are resolved where they are declared. In particular "all"
//! cannot include equations introduced later.
#[cfg(feature = "native")]
mod annual;
mod branches;
#[cfg(feature = "native")]
mod prices;
pub(crate) mod selection;
use crate::arithmetic::number;
use crate::ast::*;
use crate::error::{Diagnostic, Result};
use crate::fields::MARGINAL;
use crate::guard;
use crate::runtime::Runtime;
use crate::source::Mode;
pub(crate) use selection::Solver;
use serde_json::{Value, json};
use std::collections::BTreeMap;

/// Keep the declared order: if every remaining column is fixed, the
/// first one still receives the equation's marginal.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Pair {
    pub flipped: bool,
    pub variables: Vec<String>,
}
impl Pair {
    fn text(&self, eq: &str) -> String {
        let sign = if self.flipped { "-" } else { "" };
        if let [v] = self.variables.as_slice() {
            format!("{sign}{eq}.{v}")
        } else {
            format!("{sign}{eq}:({})", self.variables.join("|"))
        }
    }
}

#[derive(Clone, Default, Debug)]
pub struct Model {
    pub description: String,
    pub equations: Vec<String>,
    pub excluded: Vec<String>,
    pub pairs: BTreeMap<String, Pair>,
    pub options: BTreeMap<String, f64>,
    pub results: BTreeMap<String, f64>,
    pub defined: bool,
}
impl Model {
    /// Measured times, which are not part of the results.
    pub(crate) fn hidden(result: &str) -> bool {
        matches!(
            result,
            "resusd" | "resgen" | "etsolver" | "etsolve" | "etalg"
        )
    }
    pub fn snapshot(&self) -> Value {
        let results: BTreeMap<_, _> = self
            .results
            .iter()
            .filter(|(k, _)| !Self::hidden(k))
            .map(|(k, &v)| (k, number(v)))
            .collect();
        let pairs = self
            .pairs
            .iter()
            .map(|(eq, pair)| (eq, pair.text(eq)))
            .collect::<BTreeMap<_, _>>();
        json!({"description":self.description,"equations":self.equations,"excluded":self.excluded,
            "pairs":pairs,"options":self.options,"results":results})
    }
    fn add_match(&mut self, spec: &ModelSpec, eq: &str, pair: Pair, phase: Phase) -> Result<()> {
        if let Some(old) = self.pairs.get(eq)
            && old != &pair
            && phase != Phase::Check
        {
            return Err(Diagnostic::eval(
                spec.line,
                format!(
                    "Model '{}' has both '{}' and '{}'. Use '-{eq}' first to change the match",
                    spec.name,
                    old.text(eq),
                    pair.text(eq)
                ),
            ));
        }
        self.pairs.insert(eq.to_owned(), pair);
        Ok(())
    }

    fn include(&mut self, eq: &str, remove: bool) {
        let (yes, no) = if remove {
            self.pairs.remove(eq);
            (&mut self.excluded, &mut self.equations)
        } else {
            (&mut self.equations, &mut self.excluded)
        };
        no.retain(|n| n != eq);
        if !yes.iter().any(|n| n == eq) {
            yes.push(eq.into());
        }
    }
}
#[derive(Default)]
pub struct Models<'a> {
    pub list: crate::symbols::Table<Model>,
    pub order: Vec<String>,
    pub definitions: BTreeMap<String, &'a Equation>,
}
/// During the visibility pass the list is needed to check later solves.
/// Conflicting matches are diagnosed when the declaration is executed.
#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum Phase {
    Check,
    Define,
    Replace,
}

impl Models<'_> {
    pub(crate) fn declare(&mut self, spec: &ModelSpec, phase: Phase) -> Result<()> {
        let line = spec.line;
        let name = &spec.name;
        let mut model = Model {
            description: spec.description.clone(),
            ..Model::default()
        };
        if let Some(old) = self.list.get_mut(name) {
            if spec.data.is_none() {
                if old.description.is_empty() {
                    old.description.clone_from(&spec.description);
                }
                return Ok(());
            }
            if !old.description.is_empty() {
                model.description.clone_from(&old.description);
            }
        }
        if let Some(entries) = &spec.data {
            model.defined = true;
            for entry in entries {
                let eq = &entry.symbol;
                if eq == "all" && !self.order.contains(eq) {
                    let earlier = std::mem::replace(&mut model.equations, self.order.clone());
                    for n in earlier {
                        model.include(&n, false);
                    }
                    model.excluded.clear();
                } else if !entry.variables.is_empty() {
                    let pair = Pair {
                        flipped: entry.negative,
                        variables: entry.variables.clone(),
                    };
                    if phase != Phase::Check && entry.negative && model.equations.contains(eq) {
                        let text = pair.text(eq);
                        return Err(Diagnostic::eval(
                            line,
                            format!(
                                "Model '{name}': '{text}' adds the flipped equation, but '{eq}' is already in the model. '-{eq}' removes it, and '-{eq}, {text}' flips it"
                            ),
                        ));
                    }
                    model.include(eq, false);
                    model.add_match(spec, eq, pair, phase)?;
                } else if let Some(other) = self.list.get(eq) {
                    for n in &other.equations {
                        model.include(n, entry.negative);
                    }
                    if !entry.negative {
                        for (eq, pair) in &other.pairs {
                            model.add_match(spec, eq, pair.clone(), phase)?;
                        }
                    }
                } else {
                    model.include(eq, entry.negative);
                }
            }
        } else {
            model.equations.push("all".into());
        }
        if let Some(old) = self.list.get_mut(name) {
            if old.defined && phase == Phase::Define {
                return Err(Diagnostic::eval(
                    line,
                    format!("Model '{name}' is already defined (use $onMultiR to replace it)"),
                ));
            }
            model.options = std::mem::take(&mut old.options);
            model.results = std::mem::take(&mut old.results);
        }
        self.list.insert(name.clone(), model);
        Ok(())
    }
}

const RESULTS: &str = "solvestat modelstat objval objest absgap relgap resusd resgen iterusd numvar numdvar numequ numnz numinfes suminfes maxinfes meaninfes numnopt nodusd numredef marginals line procused linkused etsolve etsolver number handle domusd etalg numdepnd numvarproj numnlnz numnlins rescalc resderiv resin resout robj sysident sysver rngbndmax rngbndmin rngmatmax rngmatmin rngrhsmax rngrhsmin";
fn result_attr(attr: &str) -> bool {
    RESULTS.split_whitespace().any(|k| k == attr)
}
fn model_limits(attr: &str) -> Option<(bool, f64, f64)> {
    let inf = f64::INFINITY;
    match attr {
        "cheat" | "tolinfeas" | "tolinfrep" | "tolopt" | "tolproj" => Some((false, 0., inf)),
        "prioropt" | "scaleopt" | "cutoff" | "tryint" | "trylinear" => Some((false, -inf, inf)),
        "dictfile" | "optfile" => Some((true, 0., inf)),
        "defpoint" => Some((true, 0., 2.)),
        "solveopt" => Some((true, 0., 1.)),
        "bratio" | "domlim" | "fddelta" | "fdopt" | "holdfixed" | "iterlim" | "limcol"
        | "limrow" | "mcprholdfx" | "nodlim" | "optca" | "optcr" | "reform"
        | "requestmarginals" | "reslim" | "savepoint" | "solprint" | "solvelink" | "sysout"
        | "threads" | "workfactor" | "workspace" | "integer1" | "integer2" | "integer3"
        | "integer4" | "integer5" | "real1" | "real2" | "real3" | "real4" | "real5" => {
            crate::runtime::options::limits(attr)
        }
        _ => None,
    }
}
fn default_attr(name: &str) -> f64 {
    match name {
        "bratio" => 0.25,
        "limcol" | "limrow" => 3.,
        "requestmarginals" => -1.,
        "solprint" | "workfactor" | "solveopt" => 1.,
        "solvelink" => 2.,
        "tolinfrep" => 1e-13,
        _ => 0.,
    }
}

/// optfile is an unsigned integer, printed with six significant digits.
fn option_number(n: f64) -> String {
    if n < 1e6 {
        return n.to_string();
    }
    let raw = format!("{n:.5e}");
    let Some((mantissa, exponent)) = raw.split_once('e') else {
        return raw;
    };
    let mantissa = mantissa.trim_end_matches('0').trim_end_matches('.');
    format!("{mantissa}e+{exponent:0>2}")
}

impl Runtime<'_> {
    pub(crate) fn declare_model(&mut self, spec: &ModelSpec) -> Result<()> {
        for entry in spec.data.iter().flatten() {
            for variable in &entry.variables {
                let equation = &entry.symbol;
                // The checker has established the kinds and visibility.
                // A bare declaration may still acquire its width later.
                if let (Some(e), Some(v)) = (self.eqs.get(equation), self.vars.get(variable))
                    && (e.scalar || !e.domain.is_empty())
                    && (v.scalar || !v.domain.is_empty())
                    && self.dimension(&e.domain) != self.dimension(&v.domain)
                {
                    return Err(Diagnostic::eval(
                        spec.line,
                        format!("The dimensions of the match {equation}.{variable} do not agree"),
                    ));
                }
            }
        }
        let phase = if self.source.modes(spec.line).has(Mode::MultiR) {
            Phase::Replace
        } else {
            Phase::Define
        };
        self.models.declare(spec, phase)
    }

    pub fn set_model_attr(&mut self, r: &Reference, value: f64) -> Result<()> {
        let line = r.line;
        let model = self
            .models
            .list
            .get_mut(&r.name)
            .ok_or_else(|| Diagnostic::gap(line, "unknown model"))?;
        if !r.args.is_empty() {
            return Err(Diagnostic::eval(
                line,
                format!("Model attribute {}.{} cannot be indexed", r.name, r.attr),
            ));
        }
        let attr = r.attr.as_str();
        let result = result_attr(attr);
        let what = format!("Model attribute {}.{attr}", r.name);
        if attr == "solveopt" && value != 1. {
            return Err(Diagnostic::eval(
                line,
                format!("{what} = {value} is not supported, only 1 (merge)"),
            ));
        }
        let (whole, lo, hi) = if result {
            if attr != "number" {
                model.results.insert(r.attr.clone(), value);
                return Ok(());
            }
            (true, 0., f64::INFINITY)
        } else {
            let range = model_limits(attr).ok_or_else(|| {
                Diagnostic::eval(
                    line,
                    format!(
                        "Unknown assignable model attribute '.{attr}' on '{}'",
                        r.name
                    ),
                )
            })?;
            if crate::arithmetic::is_na(value) {
                model.options.remove(attr);
                return Ok(());
            }
            range
        };
        let shown = crate::arithmetic::repr(value);
        if !value.is_finite() || whole && value.fract() != 0. {
            let kind = if whole { "integer" } else { "numeric" };
            return Err(Diagnostic::eval(
                line,
                format!("{what} requires a finite {kind} value, got {shown}"),
            ));
        }
        if !(lo..=hi).contains(&value) {
            let range = if hi.is_infinite() {
                "non-negative".into()
            } else {
                format!("between {lo} and {hi}")
            };
            return Err(Diagnostic::eval(
                line,
                format!("{what} must be {range}, got {shown}"),
            ));
        }
        if result {
            model.results.insert(r.attr.clone(), value);
        } else {
            model.options.insert(r.attr.clone(), value);
        }
        Ok(())
    }
    pub fn model_value(&self, r: &Reference) -> Result<f64> {
        let name = &r.name;
        let model = self
            .models
            .list
            .get(name)
            .ok_or_else(|| Diagnostic::gap(r.line, "undeclared model"))?;
        let attr = &r.attr;
        if !r.args.is_empty() {
            return Err(Diagnostic::eval(
                r.line,
                format!("Model attribute {name}.{attr} cannot be indexed"),
            ));
        }
        if result_attr(attr) {
            self.results_read.borrow_mut().insert(name.clone());
            if let Some(v) = self.pending_model(r, model)? {
                return Ok(v);
            }
            return Ok(model.results.get(attr).copied().unwrap_or(0.));
        }
        if model_limits(attr).is_some() {
            return Ok(model
                .options
                .get(attr)
                .or_else(|| self.settings.get(attr))
                .copied()
                .unwrap_or_else(|| default_attr(attr)));
        }
        Err(Diagnostic::eval(
            r.line,
            format!("Unknown model attribute '.{attr}' on model '{name}'"),
        ))
    }
    fn solve_notices(&mut self, name: &str, p: &crate::generate::Problem) {
        use crate::fields::SCALE;
        let Some(model) = self.models.list.get(name) else {
            return;
        };
        let option = |key: &str| model.options.get(key).copied().unwrap_or_default();
        let mut notices = Vec::new();
        if option("scaleopt") != 0.
            && (p.cols.iter().any(|c| {
                self.vars
                    .get(&c.name)
                    .is_some_and(|f| f.get(SCALE, &c.key) != 1.)
            }) || p.rows.iter().any(|r| {
                self.eqs
                    .get(&r.name)
                    .is_some_and(|f| f.get(SCALE, &r.key) != 1.)
            }))
        {
            notices.push(format!("{name}.scaleOpt: the solvers of OpenGAMS scale the model themselves; .scale is not used"));
        }
        let number = option("optfile");
        if number != 0. {
            notices.push(format!(
                "{name}.optfile = {}: solver option files are not read by OpenGAMS",
                option_number(number)
            ));
        }
        for (attr, reason) in [
            (
                "cheat",
                "every solution counts, however small the improvement",
            ),
            ("cutoff", "no part of the search is left out"),
            ("defpoint", "solvers start from the current levels"),
            ("prioropt", "solvers choose the branching order themselves"),
            (
                "tolinfeas",
                "a row without variables may be off by 1e-6 at most",
            ),
            ("tolproj", "levels are stored as the solver returns them"),
            ("tryint", "solvers start from the current levels"),
        ] {
            // Below the 1e-6 it decides which rows are named.
            if option(attr) > if attr == "tolinfeas" { 1e-6 } else { 0. } {
                notices.push(format!("{name}.{attr} has no effect: {reason}"));
            }
        }
        if let Some((count, first, off)) = &p.off {
            let more = match count - 1 {
                0 => String::new(),
                1 => " and one more equation".into(),
                n => format!(" and {n} more equations"),
            };
            notices.push(format!(
                "In {first}{more} no variable is left, and the sides differ by {off:.1e}. GAMS stops here: \"Equation infeasible due to rhs value\". Correct the data, or set {name}.tolInfeas, which can be 1e-6 at most in OpenGAMS"
            ));
        }
        for message in notices {
            self.notice(message);
        }
    }

    pub fn solve(&mut self, stmt: &Solve) -> Result<()> {
        // Only tools that compare runs read the state before the first solve.
        let wanted = self.options.output != crate::Output::Summary && !self.options.packed;
        if wanted && self.before.is_none() {
            self.before = Some(self.snapshot());
        }
        self.system.check(stmt.line)?;
        let start = self.system.elapsed();
        let (mut p, constants, branches) =
            crate::generate::generate_at(self, stmt, Default::default())?;
        self.check_call(&p, stmt.line)?;
        let generated = self.system.elapsed() - start;
        let started = crate::clock::Instant::now();
        if let Some(format) = self.options.export {
            self.exported = Some(self.model_text(format, stmt, &p));
        }
        if crate::grid::ignore_fixed(&p) {
            self.notice(format!(
                "{}.holdFixed is ignored by asynchronous solves (see option holdFixedAsync)",
                stmt.name
            ));
        }
        self.solve_notices(&stmt.name, &p);
        p.known = self.known(stmt, &p);
        let ask = self.options.callbacks.solve && !self.check_only;
        let link = p.options.get("solvelink").copied().unwrap_or(2.) as u8;
        let solver = self.select_solver(stmt);
        let asynchronous = !self.check_only && crate::grid::asynchronous(link);
        if !p.branches.is_empty() && (self.options.export.is_some() || ask || asynchronous) {
            return Err(Diagnostic::eval(
                stmt.line,
                "ifthen with variables in its condition works only with the solvers of OpenGAMS and with solveLink 0, 1, 2 or 5, not with an export, a solve_callback or a solve in the background. Use min, max or abs where possible",
            ));
        }
        let sequence = self
            .models
            .list
            .get(&stmt.name)
            .and_then(|model| model.results.get("number"))
            .copied()
            .unwrap_or_default()
            + 1.;
        if asynchronous {
            let task = crate::grid::Task {
                s: stmt.clone(),
                p,
                constants,
                solver,
                generated,
                sequence,
            };
            self.note_solve(stmt, task.solver.requested(), true);
            return self.submit(task, link);
        }
        let mut observed = [generated, 0.];
        if !ask && !self.check_only {
            self.note_solve(stmt, solver.requested(), false);
        }
        let (result, p) = if ask {
            let (result, time) = self.ask_solution(stmt, &p, solver.requested())?;
            observed[1] = time;
            (result, p)
        } else if self.check_only {
            (crate::results::Solution::checked_model(), p)
        } else {
            let solved = self.solve_here(stmt, p, constants, branches, &solver, started);
            self.note_end();
            solved?
        };
        if !ask {
            observed[1] = started.elapsed().as_secs_f64();
        }
        self.submitted(stmt, 0., sequence)?;
        self.accept(stmt, &p, &result, observed, true, sequence)
    }

    /// The equations that did not hold after the last solve of this
    /// complementarity problem, and whose columns still start at the bound.
    fn known(&self, stmt: &Solve, p: &crate::generate::Problem) -> Vec<usize> {
        let model = self.models.list.get(&stmt.name);
        let count = model.and_then(|m| m.results.get("numredef"));
        if stmt.kind != "mcp" || count.is_none_or(|&n| n == 0.) {
            return Vec::new();
        }
        let open = |r: &crate::generate::Row| {
            r.pair.is_some_and(|j| {
                let v = &p.cols[j];
                let bound = v.initial == v.lo || v.initial == v.up;
                let slack = || self.vars.get(&v.name).map(|f| f.get(MARGINAL, &v.key));
                v.lo != v.up && bound && slack().is_some_and(|m| m.abs() > 1e-6)
            })
        };
        let rows = p.rows.iter().enumerate();
        rows.filter(|(_, r)| r.sense == "e" && open(r))
            .map(|(i, _)| i)
            .collect()
    }

    /// Solve while the program waits. It `started` when the model was ready.
    fn solve_here(
        &self,
        stmt: &Solve,
        p: crate::generate::Problem,
        constants: crate::proof::Decisions,
        branches: crate::generate::branches::Branches,
        solver: &Solver,
        started: crate::clock::Instant,
    ) -> Result<(crate::results::Solution, crate::generate::Problem)> {
        let Some((result, p, constants)) = guard::solve(solver, stmt, p, constants) else {
            // The other thread keeps its model. This is the same one.
            let (p, ..) = crate::generate::generate_at(self, stmt, Default::default())?;
            return Ok((guard::stopped(solver, &p), p));
        };
        let result = result?;
        #[cfg(feature = "native")]
        let result = if self.options.annual_retry {
            let spent = started.elapsed().as_secs_f64();
            self.last_attempt(stmt, &p, solver, &constants, result, spent)?
        } else {
            result
        };
        #[cfg(not(feature = "native"))]
        let _ = (constants, started);
        if p.branches.is_empty() {
            Ok((result, p))
        } else {
            self.settle(stmt, p, branches, solver, result)
        }
    }

    pub(crate) fn submitted(&mut self, stmt: &Solve, handle: f64, sequence: f64) -> Result<()> {
        let model = self
            .models
            .list
            .get_mut(&stmt.name)
            .ok_or_else(|| Diagnostic::gap(stmt.line, "unknown result model"))?;
        model.results.insert("number".into(), sequence);
        model.results.insert("handle".into(), handle);
        Ok(())
    }
}

impl Solver {
    fn backend(
        &self,
        stmt: &Solve,
        p: &crate::generate::Problem,
        requested: &str,
        stand_in: bool,
    ) -> Result<crate::results::Solution> {
        #[cfg(feature = "native")]
        let started = crate::clock::Instant::now();
        let result = self.search(stmt, p, requested, stand_in)?;
        #[cfg(feature = "native")]
        let result = {
            let first = f64::from(result.iterations);
            // A stand-in for a solver that is not there is our own choice.
            let named = requested != "auto" && !stand_in;
            // A second search gets what the first left of the limits.
            let rest = |q: &crate::generate::Problem| {
                let mut q = q.clone();
                let used = [
                    ("reslim", started.elapsed().as_secs_f64()),
                    ("iterlim", first),
                ];
                for (name, used) in used {
                    if let Some(limit) = q.options.get_mut(name) {
                        *limit -= used;
                        if *limit < 1. {
                            return None;
                        }
                    }
                }
                Some(q)
            };
            let again = |q: &crate::generate::Problem| {
                self.search(stmt, &rest(q)?, requested, stand_in).ok()
            };
            let until = crate::nonlinear::level::Deadline::new(p, started);
            let result = crate::nonlinear::level::settled(p, stmt, result, named, (&again, until));
            let result = crate::nonlinear::redefined::settled(p, stmt, result, &rest);
            let limit = p.options.get("reslim").copied().unwrap_or(60.);
            let left = limit - started.elapsed().as_secs_f64();
            crate::nonlinear::drifted::settled(p, stmt, result, left)
        };
        Ok(result)
    }

    fn search(
        &self,
        stmt: &Solve,
        p: &crate::generate::Problem,
        requested: &str,
        stand_in: bool,
    ) -> Result<crate::results::Solution> {
        #[cfg(not(feature = "native"))]
        let _ = (p, self.targets, stand_in);
        #[cfg(feature = "native")]
        if requested == "auglag" {
            return crate::nonlinear::solve_auglag(p, stmt);
        }
        #[cfg(feature = "native")]
        if stmt.kind == "cns"
            && (requested == "mcp"
                || requested == "auto"
                    && (cfg!(target_family = "wasm") || p.rows.len() <= 500)
                    && !opengams_native::nonlinear::available())
        {
            return crate::nonlinear::square::builtin(p, stmt, None);
        }
        #[cfg(feature = "native")]
        if requested == "clarabel" && stmt.kind == "qcp" {
            return crate::conic::solve(p, stmt);
        }
        // For large convex QCPs under automatic selection, try Clarabel first
        // and adopt its point only when exact rational verification confirms it.
        #[cfg(feature = "native")]
        let fallback_problem = if requested == "auto"
            && !stand_in
            && stmt.kind == "qcp"
            && p.rows.len() > 500
            && p.ipopt.is_empty()
            && self.targets.is_none()
            && opengams_native::precise::available()
        {
            let started = crate::clock::Instant::now();
            if let Some(confirmed) = crate::conic::try_auto(p, stmt) {
                return Ok(confirmed);
            }
            let elapsed = started.elapsed().as_secs_f64();
            if elapsed > 0.01 {
                let mut rest = p.clone();
                let limit = rest.options.get("reslim").copied().unwrap_or(60.);
                rest.options
                    .insert("reslim".into(), (limit - elapsed).max(0.01));
                Some(rest)
            } else {
                None
            }
        } else {
            None
        };
        #[cfg(feature = "native")]
        let p = fallback_problem.as_ref().unwrap_or(p);
        // Without IPOPT the built-in solver takes the models it can.
        #[cfg(feature = "native")]
        if requested == "auto"
            && selection::supports("auglag", &stmt.kind)
            && !opengams_native::nonlinear::available()
        {
            return crate::nonlinear::solve_auglag(p, stmt);
        }
        #[cfg(feature = "native")]
        if stmt.kind == "mcp" && matches!(requested, "auto" | "ipopt" | "mcp") {
            return crate::mcp::solve(p, stmt, requested);
        }
        #[cfg(feature = "native")]
        if matches!(
            stmt.kind.as_str(),
            "nlp" | "dnlp" | "qcp" | "cns" | "rminlp" | "rmiqcp"
        ) && matches!(requested, "ipopt" | "auto")
        {
            return crate::nonlinear::solve_with_restarts(
                p,
                stmt,
                if stand_in {
                    crate::nonlinear::Second::AfterFailure
                } else if requested == "auto" {
                    crate::nonlinear::Second::Always
                } else {
                    crate::nonlinear::Second::Never
                },
                self.requested()
                    .is_some_and(|n| n.eq_ignore_ascii_case("ipopt")),
                self.targets,
            );
        }
        #[cfg(feature = "native")]
        if matches!(stmt.kind.as_str(), "minlp" | "miqcp") && matches!(requested, "minlp" | "auto")
        {
            // An explicit choice of the built-in MINLP solver carries
            // over to the built-in MIP search for an affine instance.
            if p.rows.iter().all(|r| r.affine.is_some()) {
                let mip = Solve {
                    kind: "mip".into(),
                    ..stmt.clone()
                };
                let mut out = crate::linear::solve(p, &mip, "bnb")?;
                out.message = format!("The model is linear, solved as MIP: {}", out.message);
                return Ok(out);
            }
            return crate::minlp::solve(p, stmt);
        }
        if !matches!(
            requested,
            "highs" | "scipy" | "clarabel" | "simplex" | "bnb" | "auto"
        ) {
            return Err(Diagnostic::missing(
                stmt.line,
                format!("requested solver '{requested}'"),
            ));
        }
        #[cfg(feature = "native")]
        if matches!(stmt.kind.as_str(), "lp" | "mip" | "rmip") {
            return crate::linear::solve(p, stmt, requested);
        }
        Err(Diagnostic::missing(
            stmt.line,
            format!("{} solver", stmt.kind),
        ))
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn solve_notices_are_ordered_and_deduplicated() {
        let out=run(&Job{
            source:"variable x;equation e;e..x=e=0;x.scale=2;model TestM/all/;TestM.optfile=12345678;TestM.scaleOpt=1;TestM.tolproj=1;solve TestM using cns;solve TestM using cns;".into(),
            options:crate::Options{check_only:true,..Default::default()}
        });
        assert_eq!(
            out["state"]["log"],
            json!([
                "testm.scaleOpt: the solvers of OpenGAMS scale the model themselves; .scale is not used",
                "testm.optfile = 1.23457e+07: solver option files are not read by OpenGAMS",
                "testm.tolproj has no effect: levels are stored as the solver returns them"
            ]),
            "{out}"
        );
        assert_eq!(super::option_number(1e6), "1e+06");
        assert_eq!(super::option_number(3.), "3");
    }
    #[test]
    fn solve_clocks_are_inputs_and_model_overrides_are_local() {
        let mut job=Job{
            source:"variable x; equation e; e..x=e=0; model m/all/; scalars a,b,c,d,r,t,h; a=m.optcr; b=m.optca; c=m.reslim; d=m.iterlim; solve m using cns; r=m.resgen; t=m.etsolve; m.resgen=7; h=m.resgen;".into(),
            options:crate::Options{check_only:true,solve_times:Some(vec![[1.5,0.25]]),..Default::default()}
        };
        let out = run(&job);
        for (name, value) in [
            ("a", 1e-6),
            ("b", 1e-9),
            ("c", 60.),
            ("d", 100000.),
            ("r", 1.5),
            ("t", 1.75),
            ("h", 7.),
        ] {
            assert_eq!(
                out["state"]["params"][name]["records"][0][1], value,
                "{out}"
            );
        }
        job.options.solve_times = Some(vec![]);
        assert_eq!(run(&job)["unsupported"]["line"], 1);
        job.options.solve_times = Some(vec![[0.; 2]; 2]);
        assert_eq!(run(&job)["unsupported"]["line"], 1);
    }
    #[test]
    fn model_lists_and_equation_replacements_take_effect_between_solves() {
        let src = "variable z; equation e; e.. z=e=1; model m/all/; m.limrow=2; solve m using lp min z;\n$onmultir\nequation b; b..z=l=3; e..z=g=0; model m /b/, later /all/; solve m using lp min z;";
        let out = run(&Job {
            source: src.into(),
            options: crate::Options {
                check_only: true,
                ..Default::default()
            },
        });
        assert_eq!(out["solves"][0]["rows"], json!([["e", []]]), "{out}");
        assert_eq!(out["solves"][1]["rows"], json!([["b", []]]));
        assert_eq!(out["before"]["eqs"]["e"]["type"], "e");
        assert_eq!(out["state"]["eqs"]["e"]["type"], "g");
        assert!(out["before"]["models"].get("later").is_none());
        let models = &out["state"]["models"];
        assert_eq!(models["later"]["equations"], json!(["e", "b"]));
        assert_eq!(models["m"]["options"]["limrow"], 2.);
        assert_eq!(models["m"]["results"]["number"], 2.);
    }
    #[test]
    fn option_fallback_and_writable_results() {
        let src = "model m /all/;scalar a,b,c; option limrow=7; m.limrow=3; m.limrow=na; a=m.limrow;b=m.tolinfrep;m.modelstat=5; c=m.modelstat+m.iterusd;";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        let p = &out["state"]["params"];
        assert_eq!(p["a"]["records"][0][1], 7., "{out}");
        assert_eq!(p["b"]["records"][0][1], 1e-13);
        assert_eq!(p["c"]["records"][0][1], 5.);
        assert_eq!(out["state"]["models"]["m"]["options"], json!({}));
    }
    #[test]
    fn all_at_declaration_and_pair() {
        let v=run(&Job{source:"Variable x; equations a,b;a..x=l=1; b..x=g=0; model m/all-b/, n/b.x/; equation c; m.holdfixed=1;".into(),..Job::default()});
        let st = &v["state"];
        assert_eq!(st["models"]["m"]["equations"], json!(["a"]), "{v}");
        assert_eq!(st["models"]["n"]["pairs"]["b"], "b.x");
        assert_eq!(st["eqs"]["a"]["type"], "l");
    }
}
