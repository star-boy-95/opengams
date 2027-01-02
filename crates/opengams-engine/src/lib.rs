//! Standalone interpreter for OpenGAMS source text.
#![forbid(unsafe_code)]
mod algebra;
pub mod arithmetic;
pub mod ast;
#[cfg(feature = "native")]
mod auglag;
mod calendar;
mod callback;
mod check;
mod clock;
#[cfg(feature = "native")]
mod conic;
mod context;
mod data;
#[cfg(feature = "native")]
mod decimal;
mod domains;
pub mod error;
mod export;
mod fields;
pub mod gdx;
mod generate;
mod grid;
mod guard;
pub mod host;
mod index;
mod journal;
pub mod lexer;
#[cfg(feature = "native")]
mod linear;
mod listing;
pub mod log;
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

pub use callback::Callbacks;
pub use context::Context;
pub use export::Format as ExportFormat;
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

/// Options for IPOPT itself in the order of the caller. The JSON type of a
/// value decides which kind of option it is.
pub type IpoptOptions = Vec<(String, Value)>;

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
    /// Optional host limit on output materialization, never on evaluation.
    #[serde(skip)]
    pub display_limit: Option<usize>,
    /// Host default in seconds. Program and model options take precedence.
    #[serde(skip)]
    pub default_reslim: Option<u32>,
    /// Render a text listing as well as the requested structured output.
    pub listing: bool,
    /// Give the records of all symbols as packed arrays instead of nested lists.
    pub packed: bool,
    /// Whether the caller wants the records of the solves and displays, and
    /// not only the listing or the symbols.
    pub keep_solves: bool,
    pub filename: Option<String>,
    pub check_only: bool,
    /// Return the last generated linear model as text for other solvers.
    /// Nothing is solved unless the model can depend on it.
    pub export: Option<ExportFormat>,
    pub max_passes: Option<usize>,
    pub allow_file_io: bool,
    pub io_root: Option<std::path::PathBuf>,
    /// Take back the job's own file changes if it proves unsupported before
    /// its first host request. The reply then has `restart` set.
    pub undo: source::undo::Undo,
    pub allow_exec: bool,
    /// Scratch directory of the caller, for files that a later program reads.
    pub scratch: Option<std::path::PathBuf>,
    #[serde(skip)]
    pub host: Option<std::rc::Rc<dyn host::Host>>,
    /// Functions of the caller that take part in solves, and the way to them.
    pub callbacks: Callbacks,
    #[serde(skip)]
    pub caller: Option<std::rc::Rc<dyn host::Host>>,
    /// Shows messages at once. The result then has no `messages`.
    #[serde(skip)]
    pub listener: Option<std::rc::Rc<dyn log::Listener>>,
    /// Takes the detailed records of the solves, one by one.
    #[serde(skip)]
    pub recorder: Option<std::rc::Rc<dyn log::Recorder>>,
    /// Hears of each solve of the reply as soon as it ends.
    #[serde(skip)]
    pub progress: Option<std::rc::Rc<dyn log::Progress>>,
    /// The last of two that set the same option counts.
    #[serde(deserialize_with = "source::call::read")]
    pub gams_args: Option<std::collections::BTreeMap<String, String>>,
    pub solver: Option<String>,
    /// Lower-case names of solvers that only the host has installed. A solve
    /// that asks for one is unsupported here, so the host can run the program.
    pub host_solvers: Vec<String>,
    /// The host can run the program itself. A program that names one of
    /// its solvers and also runs commands then ends before the first one.
    pub host_can_run: bool,
    /// Keys are lower-case model names. A star supplies the default.
    pub ipopt_tolerances: std::collections::BTreeMap<String, IpoptTolerances>,
    pub ipopt_options: IpoptOptions,
    /// Give an annual model that fails twice in a row one more attempt, for MANAGE.
    pub annual_retry: bool,
    pub param_overrides: Option<Value>,
    /// None for API callers. The CLI also requires these custom %gams.name% inputs to be read.
    pub cli_options: Option<Vec<String>>,
    /// The state that the program starts from.
    pub context: Option<Context>,
    /// Optional ordered measurements of time and process memory for deterministic replay.
    pub system_inputs: Option<Vec<(String, f64)>>,
    /// Optional generation and solver clock readings, one pair per solve.
    pub solve_times: Option<Vec<[f64; 2]>>,
}

impl Options {
    /// Whether the output is for a host that runs programs.
    fn reports(&self) -> bool {
        matches!(self.output, Output::Detailed | Output::Summary)
    }
}

impl Default for Options {
    fn default() -> Self {
        Self {
            output: Output::Full,
            display_limit: None,
            default_reslim: None,
            listing: false,
            packed: false,
            keep_solves: true,
            filename: None,
            check_only: false,
            export: None,
            max_passes: None,
            allow_file_io: true,
            io_root: None,
            undo: Default::default(),
            allow_exec: false,
            scratch: None,
            host: None,
            callbacks: Callbacks::default(),
            caller: None,
            listener: None,
            recorder: None,
            progress: None,
            gams_args: None,
            solver: None,
            host_solvers: Vec::new(),
            host_can_run: false,
            ipopt_tolerances: Default::default(),
            ipopt_options: Vec::new(),
            annual_retry: false,
            param_overrides: None,
            cli_options: None,
            context: None,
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
    run_with_gdx(job, None)
}

/// Optionally capture final symbols in memory, independently of display limits.
/// A failed export leaves the ordinary result available with a diagnostic.
pub fn run_with_gdx(job: &Job, mut output: Option<&mut Vec<u8>>) -> Value {
    if let Some(bytes) = output.as_mut() {
        bytes.clear();
    }
    let system = runtime::System::default();
    let mut source = source::Source::default();
    source.messages.listener.clone_from(&job.options.listener);
    let mut out = match source::read(job, &mut source) {
        Ok(()) => execute(job, &source, system, output),
        Err(e) => failure(job, e, None),
    };
    if job.options.reports() && job.options.listener.is_none() {
        let run = out["messages"].take();
        let mut messages = json!(source.messages);
        if let (Value::Array(all), Value::Array(run)) = (&mut messages, run) {
            all.extend(run);
        }
        out["messages"] = messages;
    }
    out
}

fn execute(
    job: &Job,
    source: &source::Source,
    system: runtime::System,
    output: Option<&mut Vec<u8>>,
) -> Value {
    let program = match parser::parse_after(source, job.options.context.as_ref()) {
        Ok(x) => x,
        Err(e) => return failure(job, source.locate(e), None),
    };
    if let Err(e) = host::needed(&program.statements, &job.options) {
        return failure(job, source.locate(e), None);
    }
    let mut rt = runtime::Runtime::new(&program, source, &job.options);
    // An export needs results only if a statement can depend on them.
    rt.check_only |= job.options.export.is_some() && !export::needs_solves(&program.statements);
    rt.system = system;
    if job.options.reports() && !rt.check_only {
        rt.journal = journal::Journal::new();
    }
    rt.log.listener.clone_from(&job.options.listener);
    let mut out = match rt
        .call_options(false)
        .and_then(|()| rt.run())
        .and_then(|()| rt.exported.take().transpose())
    {
        Ok(exported) => {
            let mut out = json!({});
            if let Some(bytes) = output {
                match rt.export(&[], false, false).and_then(|d| rt.encode_gdx(&d)) {
                    Ok(data) => *bytes = data,
                    Err(message) => out["gdx_error"] = Value::String(message),
                }
            }
            if let Some(text) = exported {
                out["export"] = json!(text);
            }
            if job.options.listing {
                out["listing"] = rt.whole_listing("");
            }
            if job.options.output == Output::Summary {
                out["log"] = json!(rt.log);
                if job.options.param_overrides.is_some() {
                    out["params"] = json!(rt.params.declared());
                }
            } else {
                out["state"] = rt.snapshot();
                if job.options.output == Output::Detailed {
                    detail(&mut out, &mut rt, source);
                }
            }
            if job.options.output != Output::Full {
                out["values_read"] = json!(source.values_read);
            }
            out["solves"] = Value::Array(rt.kept_solves());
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
                detail(&mut out, &mut rt, source);
            }
            out
        }
    };
    // After a compile-time abort, the log is that of the source.
    let kept = job.options.reports() && job.options.listener.is_none();
    if kept && !source.aborted_no_error {
        out["messages"] = json!(rt.log);
    }
    if let Some(before) = rt.before {
        out["before"] = before;
    }
    out
}

fn detail(out: &mut Value, rt: &mut runtime::Runtime<'_>, source: &source::Source) {
    // Only lines used in reports need to cross the Python boundary.
    let mut origins = std::collections::BTreeMap::new();
    let mut lines = std::mem::take(&mut rt.taken);
    let kept = rt.solves.iter().chain(&rt.displays);
    lines.extend(kept.filter_map(|item| item["line"].as_u64()));
    for line in lines {
        if let Some(origin) = source.origin(line as usize) {
            origins.insert(line, origin);
        }
    }
    out["origins"] = json!(origins);
    out["initial_params"] = rt.initial_params.take();
    out["source"] = json!(source.text);
    out["carry"] = rt.carry();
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
        let end = format!("**** {}\n", listing::diagnostic(&err));
        out["listing"] = match rt.as_deref() {
            Some(r) if r.solved > 0 || !r.displays.is_empty() => r.whole_listing(&end),
            _ => Value::String(end),
        };
    }
    if restart {
        out["restart"] = json!(true);
    }
    // Keep completed solves and displays when a later statement is
    // unsupported. The harness still classifies the entire job as a gap.
    let (displays, solves) = rt
        .map(|r| {
            let read = r.results_read.take();
            if !read.is_empty() {
                out["results_read"] = json!(read);
            }
            (std::mem::take(&mut r.displays), r.kept_solves())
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
    fn an_error_names_the_results_that_its_statement_read() {
        let model = "variable z; equation e; e.. z=e=1; model m/all/, n/all/; solve m using lp min z; scalar s;";
        for (end, read) in [
            ("abort$(m.modelstat > 0) 'a';", json!(["m"])),
            (
                "if(m.modelstat > 0 or n.solvestat, abort 'a');",
                json!(["m", "n"]),
            ),
            (
                "if(m.numinfes + n.solvestat >= 0, abort 'a');",
                json!(["m", "n"]),
            ),
            ("s = m.modelstat; abort 'a';", Value::Null),
            ("if(m.modelstat > 0, s = 1; abort 'a');", Value::Null),
            ("abort$(m.iterlim > 0) 'a';", Value::Null),
        ] {
            let out = run(&Job {
                source: format!("{model} {end}"),
                ..Job::default()
            });
            assert_eq!(out["error"]["message"], "Aborted: a", "{out}");
            assert_eq!(out["results_read"], read, "{end}");
        }
    }
    #[test]
    fn a_host_gets_the_messages_and_keeps_its_scratch_directory() {
        let folder = std::env::temp_dir().join(format!("og-kept-{}", std::process::id()));
        std::fs::create_dir(&folder).unwrap();
        let run = |source: &str, output| {
            run(&Job {
                source: source.into(),
                options: Options {
                    output,
                    scratch: Some(folder.clone()),
                    ..Default::default()
                },
            })
        };
        let first =
            "$log one\n$onEcho > %gams.scrdir%x.inc\nscalar a /4/;\n$offEcho\nabort.noError 'two';";
        assert_eq!(
            run(first, Output::Summary)["messages"],
            json!(["one", "abort.noError: two"])
        );
        assert!(run(first, Output::Replay)["messages"].is_null());
        let next = "$include %gams.scrdir%x.inc\n$log one\nabort$(a = 4) 'x';";
        let out = run(next, Output::Detailed);
        assert_eq!(out["error"]["message"], "Aborted: x", "{out}");
        assert_eq!(out["messages"], json!(["one"]));
        let out = run("$log one\n$abort.noError 'two'", Output::Summary);
        assert_eq!(out["messages"], json!(["one", "two"]));
        let out = run("$log one\n$abort 'two'", Output::Summary);
        assert_eq!(out["messages"], json!(["one"]), "{out}");
        std::fs::remove_dir_all(&folder).unwrap();
    }
    #[test]
    fn a_summary_tells_background_solves() {
        let source = "variable z; equation e; e.. z=g=1; model m/all/; scalar h; solve m using lp min z;
            m.solvelink=3; solve m using lp min z; h = m.handle; h = readycollect(h); h = handlecollect(m.handle);";
        let out = run(&Job {
            source: source.into(),
            options: Options {
                output: Output::Summary,
                ..Default::default()
            },
        });
        assert_eq!(out["solves"][0]["background"], Value::Null, "{out}");
        assert_eq!(out["solves"][1]["background"], true, "{out}");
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
