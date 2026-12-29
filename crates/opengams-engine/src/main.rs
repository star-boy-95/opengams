//! `ogrun [file.gms]` or `ogrun --json` with a job on standard input.
#![forbid(unsafe_code)]

use opengams_engine::{Job, run};
use serde_json::json;
use std::io::{self, Read, Write};

const MAX_INPUT: u64 = 128 * 1024 * 1024;

fn read_job() -> Result<Job, String> {
    let mut args = std::env::args_os().skip(1);
    let mut arg = args.next();
    if args.next().is_some() {
        return Err("Usage: ogrun [file.gms | --json]".into());
    }
    let json = arg.as_deref() == Some("--json".as_ref());
    if json || arg.as_deref() == Some("-".as_ref()) {
        arg = None;
    }
    let input: Box<dyn Read> = match &arg {
        Some(path) => Box::new(std::fs::File::open(path).map_err(|e| e.to_string())?),
        None => Box::new(io::stdin().lock()),
    };
    let mut source = String::new();
    let size = input
        .take(MAX_INPUT + 1)
        .read_to_string(&mut source)
        .map_err(|e| e.to_string())?;
    if size as u64 > MAX_INPUT {
        return Err("Input exceeds the size limit".into());
    }
    if json {
        return serde_json::from_str(&source).map_err(|e| e.to_string());
    }
    let mut job = Job {
        source,
        ..Job::default()
    };
    if let Some(path) = arg.as_deref().map(std::path::Path::new) {
        job.options.filename = path
            .file_name()
            .map(|name| name.to_string_lossy().into_owned());
        if let Some(dir) = path.parent().filter(|dir| !dir.as_os_str().is_empty()) {
            std::env::set_current_dir(dir).map_err(|e| e.to_string())?;
        }
    }
    Ok(job)
}

fn main() -> io::Result<()> {
    let output = match read_job() {
        Ok(job) => run(&job),
        Err(message) => {
            json!({"error":{"kind":"InputError","line":1,"message":message},"solves":[]})
        }
    };
    let mut out = io::BufWriter::new(io::stdout().lock());
    serde_json::to_writer(&mut out, &output)?;
    writeln!(out)?;
    out.flush()
}
