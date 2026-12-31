//! Options of the GAMS command line that a run is given, as in
//! `--gams-arg optcr=0.05`. None of them may be dropped silently.
use crate::error::{Diagnostic, Result};

/// Options that the option statement knows too; they hold from the start
/// of the run until the program sets another value.
const STATEMENTS: &[&str] = &[
    "asyncsollst",
    "bratio",
    "checkerrorlevel",
    "cns",
    "dnlp",
    "domlim",
    "ecimplicitload",
    "emp",
    "fddelta",
    "fdopt",
    "holdfixedasync",
    "integer1",
    "integer2",
    "integer3",
    "integer4",
    "integer5",
    "intvarup",
    "iterlim",
    "limcol",
    "limrow",
    "lp",
    "maxgenericfiles",
    "mcp",
    "mcprholdfx",
    "minlp",
    "mip",
    "miqcp",
    "mpec",
    "nlp",
    "nodlim",
    "optca",
    "optcr",
    "profile",
    "profiletol",
    "qcp",
    "requestmarginals",
    "reslim",
    "rminlp",
    "rmip",
    "rmiqcp",
    "rmpec",
    "savepoint",
    "seed",
    "solprint",
    "solvelink",
    "solver",
    "strictsingleton",
    "sysout",
    "threads",
    "threadsasync",
    "workfactor",
    "workspace",
];
/// Options read where they are needed, and those about the log, the pages
/// of the listing and process folders, which mean nothing here.
const KNOWN: &[&str] = &[
    "al",
    "appendlog",
    "curdir",
    "digit",
    "errmsg",
    "errorlog",
    "execerr",
    "forlim",
    "ide",
    "ldir",
    "lf",
    "libincdir",
    "license",
    "lo",
    "logfile",
    "logoption",
    "lsttitleleftaligned",
    "maxprocdir",
    "optdir",
    "pagecontr",
    "pagesize",
    "pagewidth",
    "pc",
    "ps",
    "pw",
    "scrdir",
    "sd",
    "u1",
    "u2",
    "u3",
    "u4",
    "u5",
    "user1",
    "user2",
    "user3",
    "user4",
    "user5",
    "wdir",
    "workdir",
];

/// The name of an option; none for a user-defined `--name`.
fn option(name: &str) -> Option<String> {
    let plain = name.strip_prefix('-').unwrap_or(name);
    (!plain.starts_with('-')).then(|| plain.trim().to_ascii_lowercase())
}

/// The option that an option statement can set as well.
pub(crate) fn statement(name: &str) -> Option<String> {
    option(name).filter(|key| STATEMENTS.contains(&key.as_str()))
}

/// What to tell about an option that does nothing here.
pub(super) fn notice(name: &str, value: &str) -> Result<Option<String>> {
    let Some(key) = option(name) else {
        return Ok(None);
    };
    if ["s", "save", "fsave", "r", "restart"].contains(&key.as_str()) {
        return Err(Diagnostic::gap(
            0,
            format!(
                "Save and restart ({key}={value}). Write the data to a GDX file with execute_unload and read it with $load"
            ),
        ));
    }
    if [STATEMENTS, KNOWN]
        .iter()
        .any(|all| all.contains(&key.as_str()))
    {
        return Ok(None);
    }
    let instead = match key.as_str() {
        "gdx" => format!("; use --ogdx {value}"),
        "o" | "output" => format!("; use --lst {value}"),
        "optfile" => format!("; write m.optFile = {value}; for the model m"),
        _ => String::new(),
    };
    Ok(Some(format!(
        "The GAMS option {key}={value} has no effect in OpenGAMS{instead}"
    )))
}
