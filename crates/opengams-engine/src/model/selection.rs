//! Solver names understood by the 0.6.3 language, including documented
//! substitutions for options from commercial GAMS installations.
use crate::ast::Solve;
use crate::error::{Diagnostic, Result, quoted};
use crate::generate::Problem;
use crate::results::Solution;
use crate::runtime::Runtime;

const REGISTERED: &[&str] = &[
    "auglag", "bnb", "bonmin", "clarabel", "glpk", "highs", "ipopt", "mcp", "minlp", "scip",
    "scipy", "simplex",
];
const LINEAR: &[&str] = &[
    "cplex",
    "cplexd",
    "gurobi",
    "xpress",
    "mosek",
    "copt",
    "cbc",
    "soplex",
    "scip",
    "osicplex",
    "osigurobi",
    "osixpress",
    "osimosek",
    "osl",
    "xa",
    "bdmlp",
    "bdmlpd",
    "cplexmip",
];
const LOCAL: &[&str] = &[
    "conopt",
    "conopt3",
    "conopt4",
    "knitro",
    "minos",
    "snopt",
    "ipopth",
    "minos5",
    "minos55",
    "quadminos",
    "pathnlp",
    "msnlp",
    "oqnlp",
    "lgo",
];
/// Names that count for further model types when a program asks for them,
/// as in the table of the GAMS solver manuals. A general `option solver`
/// goes by the lists above.
const NONLINEAR: &[&str] = &[
    "antigone",
    "baron",
    "couenne",
    "gurobi",
    "lindo",
    "lindoglobal",
    "mosek",
    "octeract",
    "scip",
    "xpress",
];
const DISCRETE: &[&str] = &[
    "baron",
    "lindo",
    "lindoglobal",
    "odhcplex",
    "shot",
    "knitro",
];
const MIXED: &[&str] = &[
    "bonmin",
    "bonminh",
    "couenne",
    "dicopt",
    "sbb",
    "baron",
    "scip",
    "shot",
    "knitro",
    "antigone",
    "alphaecp",
    "lindo",
    "lindoglobal",
    "octeract",
    "xpress",
    "cplex",
    "gurobi",
    "mosek",
    "copt",
];
const MCP: &[&str] = &["path", "pathc", "pathnlp", "miles", "nlpec"];

fn proxy(name: &str, kind: &str) -> Option<&'static str> {
    match kind {
        "minlp" | "miqcp" | "rminlp" | "rmiqcp" if MIXED.contains(&name) => Some("auto"),
        "nlp" | "qcp" | "dnlp" | "cns" | "rminlp" | "rmiqcp" if LOCAL.contains(&name) => {
            Some("ipopt")
        }
        "mcp" if MCP.contains(&name) => Some("auto"),
        "lp" | "mip" | "rmip" | "qcp" if LINEAR.contains(&name) => Some("auto"),
        _ => None,
    }
}
/// A solver for this type of model that stands in for one asked for by name.
fn named(name: &str, kind: &str) -> Option<&'static str> {
    proxy(name, kind).or(match kind {
        // An explicit request for PATH also covers square systems. A
        // general `option solver = path` still concerns MCP models only.
        "cns" if matches!(name, "path" | "pathc" | "pathnlp") => Some("auto"),
        "mcp" if name == "knitro" => Some("auto"),
        "lp" | "rmip"
            if name == "ipopt" || [LOCAL, DISCRETE].iter().any(|list| list.contains(&name)) =>
        {
            Some("auto")
        }
        "mip" | "miqcp" if DISCRETE.contains(&name) => Some("auto"),
        "nlp" | "dnlp" | "qcp" | "cns" if NONLINEAR.contains(&name) => Some("ipopt"),
        _ => None,
    })
}
pub(super) fn supports(name: &str, kind: &str) -> bool {
    match name {
        "simplex" => matches!(kind, "lp" | "rmip"),
        "highs" | "glpk" | "scipy" => matches!(kind, "lp" | "rmip" | "mip"),
        "bnb" => kind == "mip",
        "auglag" => matches!(kind, "nlp" | "dnlp" | "qcp" | "rminlp" | "rmiqcp"),
        "minlp" | "bonmin" => matches!(kind, "minlp" | "miqcp"),
        "ipopt" => matches!(
            kind,
            "nlp" | "dnlp" | "qcp" | "rminlp" | "rmiqcp" | "mcp" | "cns"
        ),
        "mcp" => matches!(kind, "cns" | "mcp"),
        "scip" => matches!(
            kind,
            "lp" | "rmip" | "mip" | "qcp" | "miqcp" | "rmiqcp" | "nlp" | "rminlp" | "minlp"
        ),
        "clarabel" => matches!(kind, "lp" | "rmip" | "qcp"),
        _ => false,
    }
}
fn applies(name: &str, kind: &str) -> bool {
    supports(name, kind)
        || proxy(name, kind).is_some()
        || ![REGISTERED, LINEAR, LOCAL, MIXED, MCP]
            .iter()
            .any(|names| names.contains(&name))
}
fn error(msg: String) -> Diagnostic {
    // SolverError, unlike a generation error, has no source location.
    Diagnostic::new("SolverError", 0, 0, msg)
}

/// Capture solver preferences at submission, before further statements
/// can replace model options or select a different solver.
#[derive(Clone)]
pub(crate) struct Solver {
    pub(super) name: String,
    /// Installed only for the host, which then has to run the program.
    foreign: bool,
    /// The host has an IPOPT that this library cannot load.
    host_ipopt: bool,
    pub(super) targets: Option<crate::IpoptTolerances>,
    pub(super) ipopt: crate::IpoptOptions,
}

impl Runtime<'_> {
    pub(super) fn select_solver(&self, stmt: &Solve) -> Solver {
        let kind = &stmt.kind;
        let name = self
            .options
            .solver
            .as_deref()
            .filter(|s| !s.is_empty())
            .or_else(|| self.solver_names.get(kind).map(String::as_str))
            .or_else(|| {
                self.solver_names
                    .get("solver")
                    .map(String::as_str)
                    .filter(|n| applies(n, kind))
            })
            .unwrap_or("auto");
        let settings = &self.options.ipopt_tolerances;
        let host = |name: &str| {
            let mut solvers = self.options.host_solvers.iter();
            solvers.any(|n| n.eq_ignore_ascii_case(name))
        };
        #[cfg(feature = "native")]
        let missing = !opengams_native::nonlinear::available();
        #[cfg(not(feature = "native"))]
        let missing = false;
        Solver {
            name: name.into(),
            foreign: host(name),
            host_ipopt: missing && host("ipopt"),
            targets: settings
                .get(&stmt.name)
                .or_else(|| settings.get("*"))
                .copied(),
            ipopt: self.options.ipopt_options.clone(),
        }
    }
}

impl Solver {
    /// The solver that the program or the caller asks for.
    pub(crate) fn requested(&self) -> Option<&str> {
        (self.name != "auto").then_some(self.name.as_str())
    }

    /// Both synchronous and queued jobs price only the incumbent that
    /// survives the original model's constant-row decisions.
    pub(crate) fn solve(
        &self,
        stmt: &Solve,
        p: &mut Problem,
        constants: &crate::proof::Decisions,
    ) -> Result<Solution> {
        #[cfg(feature = "native")]
        let started = std::time::Instant::now();
        p.ipopt = self.ipopt.clone();
        let mut result = constants.solve(p, |model, bad| self.candidate(stmt, model, bad))?;
        result.describe_integer_solution();
        #[cfg(feature = "native")]
        let result = super::prices::attach(stmt, p, result, started, |s, model, bad| {
            // Pricing always uses automatic selection for the continuous
            // problem. Enter below this wrapper so it cannot price again.
            Self {
                name: "auto".into(),
                foreign: false,
                host_ipopt: self.host_ipopt,
                targets: self.targets,
                ipopt: self.ipopt.clone(),
            }
            .candidate(s, model, bad)
        });
        Ok(result)
    }

    fn candidate(&self, stmt: &Solve, p: &Problem, infeasible: Option<&str>) -> Result<Solution> {
        let kind = &stmt.kind;
        let name = self.name.as_str();
        if let Some(reason) = infeasible {
            return Ok(Solution {
                model_status: 4,
                solve_status: 1,
                message: reason.into(),
                solver: name.into(),
                ..Default::default()
            });
        }
        if self.foreign {
            return Err(Diagnostic::missing(
                stmt.line,
                format!("solver {}", quoted(name)),
            ));
        }
        #[cfg(feature = "native")]
        if kind != "mcp" {
            crate::nonlinear::check_options(p, stmt.line)?;
        }
        let lower = name.to_ascii_lowercase();
        // It is the better choice for these models, except by name.
        if self.host_ipopt
            && !matches!(lower.as_str(), "auglag" | "mcp")
            && (supports("ipopt", kind)
                || supports("minlp", kind) && p.rows.iter().any(|r| r.affine.is_none()))
        {
            return Err(Diagnostic::gap(stmt.line, "solver 'ipopt'"));
        }
        let substitute = named(&lower, kind);
        let requested = substitute.unwrap_or(&lower);
        let linear_mixed = matches!(kind.as_str(), "minlp" | "miqcp")
            && p.rows.iter().all(|r| r.affine.is_some())
            && matches!(requested, "highs" | "scipy" | "glpk" | "auto");
        let mip;
        let problem_kind = if linear_mixed {
            mip = Solve {
                line: stmt.line,
                name: stmt.name.clone(),
                kind: "mip".into(),
                objective: stmt.objective.clone(),
                maximize: stmt.maximize,
            };
            &mip
        } else {
            stmt
        };
        if requested != "auto" {
            if !REGISTERED.contains(&requested) {
                return Err(error(format!(
                    "Unknown solver {}. Registered solvers: {}",
                    quoted(name),
                    REGISTERED.join(", ")
                )));
            }
            #[cfg(feature = "native")]
            if requested == "ipopt"
                && supports(requested, kind)
                && !opengams_native::nonlinear::available()
            {
                return Err(error(if substitute.is_some() {
                    format!(
                        "Requested solver {} is a commercial solver that OpenGAMS does not provide, and its substitute IPOPT is not installed. Run: pip install 'opengams[ipopt]' (or 'opengams[manage]')",
                        quoted(name)
                    )
                } else {
                    format!(
                        "Solver {} is registered but not installed/available on this machine.",
                        quoted(name)
                    )
                }));
            }
            if !supports(requested, &problem_kind.kind) {
                return Err(error(format!(
                    "Solver '{requested}' does not support {} models",
                    kind.to_ascii_uppercase()
                )));
            }
            if matches!(requested, "scip" | "glpk" | "bonmin") {
                let other = match problem_kind.kind.as_str() {
                    "lp" | "rmip" | "mip" => "highs",
                    "minlp" | "miqcp" => "minlp",
                    _ => "ipopt",
                };
                return Err(error(format!(
                    "Solver {} is not part of the Rust engine. Choose '{other}' for this {} model, or leave the choice to OpenGAMS",
                    quoted(name),
                    kind.to_ascii_uppercase()
                )));
            }
        }
        // Another local solver by name leaves the choice of a second one
        // to OpenGAMS, as `ipopt` itself does not.
        let stand_in = substitute == Some("ipopt");
        let mut result = match self.backend(problem_kind, p, requested, stand_in) {
            // What a solver or its checks cannot decide is the outcome of
            // this solve. The program goes on.
            Err(e) if e.kind == "Unsupported" && !e.missing => Solution {
                model_status: 12,
                solve_status: 4,
                solver: requested.into(),
                message: e.message,
                ..Default::default()
            },
            result => result?,
        };
        if substitute.is_some() {
            let instead = if stand_in {
                "starting with 'ipopt' under automatic selection".to_string()
            } else {
                format!("using '{}' instead", result.solver)
            };
            result.notice = if lower == "ipopt" {
                format!(
                    "OpenGAMS does not use 'ipopt' for {} models; {instead}",
                    kind.to_ascii_uppercase()
                )
            } else {
                format!(
                    "Requested solver {} is not available; {instead}",
                    quoted(name)
                )
            };
            if stand_in && result.solver == "auglag" && matches!(result.model_status, 2 | 3) {
                // An open end asks the host for the usual words on the outcome.
                result.message = format!(
                    "ipopt did not confirm a solution; using 'auglag' instead; {}",
                    result.message
                );
            }
        }
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, run};
    #[test]
    fn applicability_of_general_preferences() {
        assert!(!applies("cplex", "mcp"));
        assert!(!applies("ipopt", "lp"));
        assert!(applies("cplexx", "lp"));
        assert_eq!(proxy("conopt4", "nlp"), Some("ipopt"));
        assert_eq!(proxy("knitro", "rminlp"), Some("auto"));
        assert_eq!(proxy("path", "mcp"), Some("auto"));
        // By name for one type of model, but not as the general solver.
        assert_eq!(named("conopt", "lp"), Some("auto"));
        assert_eq!(proxy("conopt", "lp"), None);
        assert_eq!(named("baron", "nlp"), Some("ipopt"));
        assert_eq!(named("conopt", "mip"), None);
        assert_eq!(named("cplex", "nlp"), None);
    }
    #[test]
    fn specific_requests_report_unsupported_model_types() {
        for (request, text) in [
            ("lp=auglag", "Solver 'auglag' does not support LP models"),
            ("solver=cplexx", "Unknown solver 'cplexx'"),
        ] {
            let out = run(&Job {
                source: format!(
                    "option {request}; variable z;equation a;a..z=e=1;model m/all/; solve m using lp min z;"
                ),
                ..Default::default()
            });
            assert_eq!(out["error"]["kind"], "SolverError", "{out}");
            assert_eq!(out["error"]["line"], 0);
            assert!(out["error"]["message"].as_str().unwrap().starts_with(text));
        }
    }
    #[cfg(feature = "native")]
    #[test]
    fn another_local_solver_leaves_the_second_attempt_to_the_search() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        // IPOPT does not solve this: every term has a kink in the domain.
        let median = |solver: &str| {
            let out = run(&Job {
                source: format!(
                    "set i/1*4/; parameter a(i)/1 0.3,2 1.7,3 2.2,4 5/; variables x,z; equation e;
                     e.. z=e=sum(i,sqrt(sqr(x-a(i)))); model m/all/; option nlp={solver};
                     solve m using nlp min z;"
                ),
                options: crate::Options {
                    output: crate::Output::Detailed,
                    ..Default::default()
                },
            });
            out["solves"][0].clone()
        };
        for solver in ["conopt", "minos"] {
            let out = median(solver);
            assert_eq!(out["model_status"], 2, "{out}");
            assert!((out["primal"][0].as_f64().unwrap() - 5.2).abs() < 1e-6);
            let message = format!(
                "Requested solver '{solver}' is not available; starting with 'ipopt' under \
                 automatic selection; ipopt did not confirm a solution; using 'auglag' instead; Locally optimal solution found"
            );
            assert_eq!(out["report"]["message"], message);
        }
        assert_ne!(median("ipopt")["model_status"], 2);
    }
    #[cfg(feature = "native")]
    #[test]
    fn solvers_left_out_of_the_engine_name_a_replacement() {
        for (kind, solver, text) in [
            (
                "lp",
                "glpk",
                "Solver 'glpk' is not part of the Rust engine. Choose 'highs' for this LP model",
            ),
            ("nlp", "glpk", "Solver 'glpk' does not support NLP models"),
        ] {
            let out = run(&Job {
                source: format!(
                    "option {kind}={solver}; variable z;equation a;a..z=e=1;model m/all/; solve m using {kind} min z;"
                ),
                ..Default::default()
            });
            let message = out["error"]["message"].as_str().unwrap_or_default();
            assert!(message.starts_with(text), "{out}");
        }
    }
    #[cfg(feature = "native")]
    #[test]
    fn a_solver_of_the_host_leaves_the_program_to_the_host() {
        let solve = |request: &str, installed: &[&str]| {
            run(&Job {
                source: format!(
                    "{request} variable z;equation a;a..z=e=1;model m/all/; solve m using lp min z;"
                ),
                options: crate::Options {
                    host_solvers: installed.iter().map(|s| s.to_string()).collect(),
                    ..Default::default()
                },
            })
        };
        // SCIP is otherwise replaced and GLPK refused.
        for (request, name) in [("option lp=SCIP;", "scip"), ("option solver=glpk;", "glpk")] {
            let out = solve(request, &[name]);
            assert!(out["unsupported"].is_object(), "{out}");
            assert!(solve(request, &[])["unsupported"].is_null());
        }
        let out = solve("", &["scip", "glpk"]);
        assert_eq!(out["solves"][0]["model_status"], 1, "{out}");
    }
    #[cfg(feature = "native")]
    #[test]
    fn linear_integer_models_use_the_linear_backend() {
        let a=run(&Job{source:"option minlp=dicopt;binary variable x; variable z;equation a;a..z=e=x;model m/all/;solve m using minlp max z;".into(),..Default::default()});
        assert_eq!(a["solves"][0]["type"], "minlp", "{a}");
        assert_eq!(a["solves"][0]["objective"], 1., "{a}");
    }
}
