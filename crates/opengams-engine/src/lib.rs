//! Standalone interpreter for OpenGAMS source text.
#![forbid(unsafe_code)]
mod algebra;
pub mod arithmetic;
pub mod ast;
#[cfg(feature = "native")]
mod auglag;
mod check;
mod data;
#[cfg(feature = "native")]
mod decimal;
mod domains;
pub mod error;
mod fields;
pub mod gdx;
mod generate;
mod grid;
pub mod host;
mod index;
pub mod lexer;
#[cfg(feature = "native")]
mod linear;
mod listing;
#[cfg(feature = "native")]
mod mcp;
#[cfg(feature = "native")]
mod minlp;
mod model;
#[cfg(feature = "native")]
mod nonlinear;
pub mod parser;
mod proof;
mod put;
mod random;
mod rational;
mod results;
mod runtime;
#[cfg(feature = "native")]
mod scaling;
pub mod source;
mod sparse;
mod special;
pub mod store;
mod symbols;
pub mod tape;

use serde::Deserialize;
use serde_json::{Value, json};

/// One isolated run. Source jobs from the CLI and from hosts use the same path.
#[derive(Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Job {
    pub source: String,
    #[serde(default)]
    pub options: Options,
}

/// Solver convergence targets supplied by the calling application.
/// These do not change the independent solution verification tolerances.
#[derive(Clone, Copy, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct IpoptTolerances {
    pub tol: f64,
    pub constr_viol_tol: f64,
}

/// Full observations are the default for the parity CLI. A host that
/// needs just solve reports and files can skip materializing every symbol.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Output {
    #[default]
    Full,
    /// Full observations plus host metadata and each generated problem.
    Detailed,
    /// Full observations plus per-solve reports for integrated comparison.
    Replay,
    Summary,
}

#[derive(Debug, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Options {
    pub output: Output,
    /// Render a text listing as well as the requested structured output.
    pub listing: bool,
    pub filename: Option<String>,
    pub check_only: bool,
    pub max_passes: Option<usize>,
    pub allow_file_io: bool,
    pub io_root: Option<std::path::PathBuf>,
    /// Take back the job's own file changes if it proves unsupported before
    /// its first host request. The reply then has `restart` set.
    pub undo: source::undo::Undo,
    pub allow_exec: bool,
    #[serde(skip)]
    pub host: Option<std::rc::Rc<dyn host::Host>>,
    pub gams_args: Option<std::collections::BTreeMap<String, String>>,
    pub solver: Option<String>,
    /// Lower-case names of solvers that only the host has installed. A solve
    /// that asks for one is unsupported here, so the host can run the program.
    pub host_solvers: Vec<String>,
    /// Keys are lower-case model names. A star supplies the default.
    pub ipopt_tolerances: std::collections::BTreeMap<String, IpoptTolerances>,
    pub param_overrides: Option<Value>,
    /// Optional ordered measurements of time and process memory for deterministic replay.
    pub system_inputs: Option<Vec<(String, f64)>>,
    /// Optional generation and solver clock readings, one pair per solve.
    pub solve_times: Option<Vec<[f64; 2]>>,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            output: Output::Full,
            listing: false,
            filename: None,
            check_only: false,
            max_passes: None,
            allow_file_io: true,
            io_root: None,
            undo: Default::default(),
            allow_exec: false,
            host: None,
            gams_args: None,
            solver: None,
            host_solvers: Vec::new(),
            ipopt_tolerances: Default::default(),
            param_overrides: None,
            system_inputs: None,
            solve_times: None,
        }
    }
}

/// Keep all temporary files of this process in a folder that the host
/// removes, even if the process is killed. Only the first call counts.
pub fn set_temporary_folder(path: std::path::PathBuf) -> bool {
    source::inherited_environment();
    source::files::set_temporary_folder(path)
}

pub fn run(job: &Job) -> Value {
    let system = runtime::System::default();
    let source = match source::preprocess(job) {
        Ok(x) => x,
        Err(e) => return failure(job, e, None),
    };
    let program = match parser::parse(&source) {
        Ok(x) => x,
        Err(e) => return failure(job, source.locate(e), None),
    };
    let mut rt = runtime::Runtime::new(&program, &source, &job.options);
    rt.system = system;
    let mut out = match rt.run() {
        Ok(()) => {
            let mut out = json!({});
            if job.options.listing {
                out["listing"] = Value::String(rt.listing_text());
            }
            if job.options.output == Output::Summary {
                out["log"] = json!(rt.log);
            } else {
                out["state"] = rt.snapshot();
                if job.options.output == Output::Detailed {
                    detail(&mut out, &mut rt, &source);
                }
            }
            if job.options.output != Output::Full {
                out["values_read"] = json!(source.values_read);
            }
            out["solves"] = Value::Array(std::mem::take(&mut rt.solves));
            out
        }
        Err(e) => {
            let mut out = failure(job, source.locate(e), Some(&mut rt));
            // A caller can look at everything computed before the error.
            if !rt.initial_params.is_null() && out.get("error").is_some() {
                if let Value::Array(displays) = out["displays"].take() {
                    rt.displays = displays;
                }
                out["state"] = rt.snapshot();
                detail(&mut out, &mut rt, &source);
            }
            out
        }
    };
    if let Some(before) = rt.before {
        out["before"] = before;
    }
    out
}

fn detail(out: &mut Value, rt: &mut runtime::Runtime<'_>, source: &source::Source) {
    out["initial_params"] = rt.initial_params.take();
    out["source"] = json!(source.text);
    out["values_read"] = json!(source.values_read);
}

fn failure(job: &Job, mut err: error::Diagnostic, rt: Option<&mut runtime::Runtime<'_>>) -> Value {
    let mut restart = false;
    if err.kind == "Unsupported" {
        match job.options.undo.restore() {
            Ok(clean) => restart = clean,
            Err(why) => err.message += &format!("; its file changes could not be undone: {why}"),
        }
    }
    if err.file.is_none() && err.line != 0 {
        err.file = job.options.filename.clone();
    }
    let mut out = if err.kind == "Unsupported" {
        json!({"unsupported":err})
    } else {
        json!({"error":err})
    };
    if job.options.listing && err.kind != "Unsupported" {
        let prefix = rt
            .as_deref()
            .filter(|r| !r.solves.is_empty() || !r.displays.is_empty())
            .map(|r| r.listing_text())
            .unwrap_or_default();
        out["listing"] = Value::String(format!("{prefix}**** {}\n", listing::diagnostic(&err)));
    }
    if restart {
        out["restart"] = json!(true);
    }
    // Keep completed solves and displays when a later statement is
    // unsupported. The harness still classifies the entire job as a gap.
    let (displays, solves) = rt
        .map(|r| {
            (
                std::mem::take(&mut r.displays),
                std::mem::take(&mut r.solves),
            )
        })
        .unwrap_or_default();
    out["displays"] = Value::Array(displays);
    out["solves"] = Value::Array(solves);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn listing_before_runtime_error() {
        for stop in ["abort 'stop here';", "scalar a; a=1/0;"] {
            let out = run(&Job {
                source: format!(
                    "variable z; equation e; e.. z=e=3; model m/all/; solve m using lp min z; display z.l; {stop}"
                ),
                options: Options {
                    listing: true,
                    ..Default::default()
                },
            });
            let text = out["listing"].as_str().unwrap();
            let (before, _) = text.split_once("**** EvaluationError").expect(text);
            assert!(
                before.contains("SOLVER STATUS")
                    && before.contains("E x e c u t i o n")
                    && before.contains("3.000"),
                "{text}"
            );
        }
    }

    #[test]
    fn gap_does_not_discard_completed_solves() {
        let source = "variable z; equation e; e.. z=e=1; model m/all/; solve m using lp min z; display z.l; scalar t; t=timeelapsed;";
        let out = run(&Job {
            source: source.into(),
            options: Options {
                check_only: true,
                system_inputs: Some(vec![]),
                ..Default::default()
            },
        });
        assert!(out["unsupported"].is_object(), "{out}");
        assert_eq!(out["solves"][0]["model_status"], 14, "{out}");
        assert_eq!(out["displays"].as_array().unwrap().len(), 1);
    }
    #[test]
    fn refuses_invalid_collect() {
        let job = Job {
            source: "* comment\n\nexecute_loadhandle 'a.gdx';".into(),
            ..Job::default()
        };
        assert_eq!(run(&job)["error"]["line"], 3);
        assert!(run(&Job::default())["state"].is_object());
    }
}
