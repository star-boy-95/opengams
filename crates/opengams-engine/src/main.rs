//! `ogrun [file.gms]` or `ogrun --json` with a job on standard input.
#![forbid(unsafe_code)]

use opengams_engine::{Job, run};
use serde_json::json;
use std::io::{self, BufRead, Read, Write};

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

// Trusted replay protocol. The driver supplies a fresh working directory per
// line. Only the single-threaded CLI changes directory, never the library.
fn batch() -> io::Result<()> {
    let mut input = io::stdin().lock();
    let mut out = io::BufWriter::new(io::stdout().lock());
    let mut line = String::new();
    let home = std::env::current_dir()?;
    loop {
        line.clear();
        let size = input.by_ref().take(MAX_INPUT + 1).read_line(&mut line)?;
        if size == 0 {
            return Ok(());
        }
        if size as u64 > MAX_INPUT {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "Job too large"));
        }
        let (output, elapsed) = match serde_json::from_str::<(std::path::PathBuf, Job)>(&line) {
            Ok((dir, job)) => {
                std::env::set_current_dir(dir)?;
                let start = std::time::Instant::now();
                let result = run(&job);
                let elapsed = start.elapsed().as_secs_f64();
                std::env::set_current_dir(&home)?;
                (result, elapsed)
            }
            Err(err) => (
                json!({"error":{"kind":"InputError","line":1,"message":err.to_string()},"solves":[]}),
                0.0,
            ),
        };
        serde_json::to_writer(&mut out, &(output, elapsed))?;
        writeln!(out)?;
        out.flush()?;
    }
}

fn main() -> io::Result<()> {
    if std::env::args_os().skip(1).eq(["--batch"]) {
        return batch();
    }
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
