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
fn receive() -> io::Result<String> {
    let mut line = String::new();
    let size = io::stdin()
        .lock()
        .take(MAX_INPUT + 1)
        .read_line(&mut line)?;
    if size as u64 > MAX_INPUT {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Message too large",
        ));
    }
    Ok(line)
}

fn send(value: &impl serde::Serialize) -> io::Result<()> {
    let mut out = io::BufWriter::new(io::stdout().lock());
    serde_json::to_writer(&mut out, value)?;
    writeln!(out)?;
    out.flush()
}

#[derive(Debug)]
struct Bridge;
impl opengams_engine::host::Host for Bridge {
    fn invoke(
        &self,
        request: &serde_json::Value,
        lookup: &dyn Fn(&str, bool) -> serde_json::Value,
    ) -> Result<serde_json::Value, String> {
        send(&json!({"host":request})).map_err(|why| why.to_string())?;
        loop {
            let reply: serde_json::Value =
                serde_json::from_str(&receive().map_err(|why| why.to_string())?)
                    .map_err(|why| why.to_string())?;
            if let Some(name) = reply.get("get").and_then(|v| v.as_str()) {
                let records = reply["records"].as_bool().unwrap_or(true);
                send(&lookup(name, records)).map_err(|why| why.to_string())?;
            } else {
                return Ok(reply);
            }
        }
    }
}

fn batch(hosted: bool) -> io::Result<()> {
    let home = std::env::current_dir()?;
    loop {
        let line = receive()?;
        if line.is_empty() {
            return Ok(());
        }
        let (output, elapsed) = match serde_json::from_str::<(std::path::PathBuf, Job)>(&line) {
            Ok((dir, mut job)) => {
                if hosted && job.options.allow_exec && job.options.allow_file_io {
                    job.options.host = Some(std::rc::Rc::new(Bridge));
                }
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
        send(&(output, elapsed))?;
    }
}

fn main() -> io::Result<()> {
    if std::env::args_os().skip(1).eq(["--batch"]) {
        return batch(false);
    }
    if std::env::args_os().skip(1).eq(["--batch-host"]) {
        return batch(true);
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
