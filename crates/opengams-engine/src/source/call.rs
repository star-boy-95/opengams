//! Options of the GAMS command line that a run is given, as in
//! `--gams-arg optcr=0.05`. None of them may be dropped silently.
use crate::error::{Diagnostic, Result};
use std::collections::HashMap;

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
    "jobtrace",
    "jt",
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

/// The two names of an option in `%gams.name%`: "We can either use the short
/// or long name on the command line and in the compile-time variable."
const SYNONYMS: &[[&str; 2]] = &[
    ["jt", "jobtrace"],
    ["lo", "logoption"],
    ["lf", "logfile"],
    ["ps", "pagesize"],
    ["pw", "pagewidth"],
    ["sd", "scrdir"],
    ["u1", "user1"],
    ["u2", "user2"],
    ["u3", "user3"],
    ["u4", "user4"],
    ["u5", "user5"],
    ["wdir", "workdir"],
];

/// The value that the call gives to an option, by either name.
pub(super) fn value<'a>(given: &'a HashMap<String, String>, name: &str) -> Option<&'a String> {
    given.get(name).or_else(|| {
        let pair = SYNONYMS.iter().find(|pair| pair.contains(&name))?;
        pair.iter().find_map(|other| given.get(*other))
    })
}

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
