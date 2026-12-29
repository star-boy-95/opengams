//! Standalone interpreter for OpenGAMS source text.
#![forbid(unsafe_code)]
pub mod gdx;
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

#[derive(Debug, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Options {
    pub filename: Option<String>,
    pub check_only: bool,
    pub allow_file_io: bool,
    pub allow_exec: bool,
    pub gams_args: Option<std::collections::BTreeMap<String, String>>,
    pub solver: Option<String>,
    pub param_overrides: Option<Value>,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            filename: None,
            check_only: false,
            allow_file_io: true,
            allow_exec: false,
            gams_args: None,
            solver: None,
            param_overrides: None,
        }
    }
}

pub fn run(job: &Job) -> Value {
    if let Some((line, _)) = job
        .source
        .lines()
        .enumerate()
        .find(|(_, s)| !s.trim().is_empty() && !s.starts_with('*'))
    {
        return json!({"unsupported":{"line":line + 1,"file":job.options.filename,"message":"source statements are not implemented yet"}});
    }
    json!({"state":{"title":"","labels":[],"names":{},"aliases":{},"acronyms":[],
        "sets":{},"params":{},"vars":{},"eqs":{},"models":{},"displays":[],"log":[]},"solves":[]})
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn refuses_unhandled_code() {
        let job = Job {
            source: "* comment\n\nsolve m using mcp;".into(),
            ..Job::default()
        };
        assert_eq!(run(&job)["unsupported"]["line"], 3);
        assert!(run(&Job::default())["state"].is_object());
    }
}
