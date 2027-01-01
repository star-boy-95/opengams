//! Options of the GAMS command line that a run is given, as in
//! `--gams-arg optcr=0.05`. None of them may be dropped silently.
use crate::error::{Diagnostic, Result};
use crate::source::modes::Mode;
use serde::de::{Deserializer, MapAccess, Visitor};
use std::collections::BTreeMap;

type Read<E, T = Option<BTreeMap<String, String>>> = std::result::Result<T, E>;

/// Options that the option statement knows too; they hold from the start
/// of the run until the program sets another value.
const STATEMENTS: &[&str] = &[
    "asyncsollst",
    "bratio",
    "checkerrorlevel",
    "cns",
    "decimals",
    "dispwidth",
    "dnlp",
    "domlim",
    "ecimplicitload",
    "emp",
    "fddelta",
    "fdopt",
    "holdfixed",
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
    "solveopt",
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

/// Other names of an option, with the one used here: "We can either use the
/// short or long name on the command line and in the compile-time variable."
const SYNONYMS: &[[&str; 2]] = &[
    ["a", "action"],
    ["ae", "appendexpand"],
    ["ao", "appendout"],
    ["appendlog", "al"],
    ["cdir", "curdir"],
    ["cp", "compilerpreview"],
    ["df", "dformat"],
    ["dp", "dumpparms"],
    ["dplp", "dumpparmslogprefix"],
    ["ef", "expand"],
    ["er", "errorlog"],
    ["etl", "etlim"],
    ["ey", "eolonly"],
    ["fw", "forcework"],
    ["gdir", "griddir"],
    ["gscript", "gridscript"],
    ["hl", "heaplimit"],
    ["i", "input"],
    ["idir", "inputdir"],
    ["jobtrace", "jt"],
    ["ldir", "libincdir"],
    ["ll", "logline"],
    ["logfile", "lf"],
    ["logoption", "lo"],
    ["maxexecerror", "execerr"],
    ["mp", "multipass"],
    ["nosolveskip", "sys12"],
    ["o", "output"],
    ["pagecontr", "pc"],
    ["pagesize", "ps"],
    ["pagewidth", "pw"],
    ["pdir", "putdir"],
    ["pf", "parmfile"],
    ["pfile", "profilefile"],
    ["ptol", "profiletol"],
    ["r", "restart"],
    ["rf", "reference"],
    ["rfln", "referencelineno"],
    ["rn", "restartnamed"],
    ["s", "save"],
    ["scntr", "solvercntr"],
    ["sd", "scrdir"],
    ["sdict", "solverdict"],
    ["sdir", "sysincdir"],
    ["se", "scrext"],
    ["sf", "scriptfrst"],
    ["sinst", "solverinst"],
    ["sl", "solvelink"],
    ["smatr", "solvermatr"],
    ["sn", "scrnam"],
    ["so", "saveobfuscate"],
    ["sp", "savepoint"],
    ["ssolu", "solversolu"],
    ["sstat", "solverstat"],
    ["tf", "tformat"],
    ["tl", "tracelevel"],
    ["u1", "user1"],
    ["u2", "user2"],
    ["u3", "user3"],
    ["u4", "user4"],
    ["u5", "user5"],
    ["workdir", "wdir"],
    ["xs", "xsave"],
    ["xso", "xsaveobfuscate"],
];

/// One name for both that an option may have.
pub(super) fn canonical(name: &str) -> &str {
    let pair = SYNONYMS.iter().find(|pair| pair[0] == name);
    pair.map_or(name, |pair| pair[1])
}

/// Whether the program has read `%gams.name%`, by either name.
pub(crate) fn was_read(values: &BTreeMap<String, Vec<String>>, name: &str) -> bool {
    let mut read = values.keys().filter_map(|key| key.strip_prefix("gams."));
    read.any(|key| canonical(key) == canonical(name))
}

/// The name of an option, which may follow a dash or a slash; none for a
/// user-defined `--name`.
fn option(name: &str) -> Option<String> {
    let plain = name.strip_prefix(['-', '/']).unwrap_or(name);
    (!plain.starts_with('-')).then(|| plain.trim().to_ascii_lowercase())
}

/// The same with one name for both that it may have.
pub(super) fn key(name: &str) -> Option<String> {
    option(name).map(|name| canonical(&name).to_owned())
}

/// Read the options in their order: "If an option is specified repeatedly,
/// the last specification sets the option", under whichever of its names.
pub(crate) fn read<'de, D: Deserializer<'de>>(input: D) -> Read<D::Error> {
    struct Last;
    impl<'de> Visitor<'de> for Last {
        type Value = BTreeMap<String, String>;
        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("a map of options")
        }
        fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Read<A::Error, Self::Value> {
            let mut last = BTreeMap::new();
            while let Some((name, value)) = map.next_entry::<String, String>()? {
                let same = |other: &str| match (key(&name), key(other)) {
                    (None, None) => name.eq_ignore_ascii_case(other),
                    (one, two) => one == two,
                };
                last.retain(|other: &String, _| !same(other));
                last.insert(name, value);
            }
            Ok(last)
        }
    }
    struct Given;
    impl<'de> Visitor<'de> for Given {
        type Value = Option<BTreeMap<String, String>>;
        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("a map of options or null")
        }
        fn visit_none<E>(self) -> Read<E> {
            Ok(None)
        }
        fn visit_unit<E>(self) -> Read<E> {
            Ok(None)
        }
        fn visit_some<D: Deserializer<'de>>(self, input: D) -> Read<D::Error> {
            input.deserialize_map(Last).map(Some)
        }
    }
    input.deserialize_option(Given)
}

/// The value that the call gives to an option, by either name.
pub(crate) fn value<'a>(options: &'a crate::Options, name: &str) -> Option<&'a str> {
    let mut args = options.gams_args.iter().flatten();
    args.find_map(|(given, value)| {
        (key(given).as_deref() == Some(canonical(name))).then_some(value.as_str())
    })
}

/// The dollar control option that an option of the call sets for the start.
pub(super) fn mode(name: &str, value: &str) -> Option<(Mode, bool)> {
    let on = match value.trim().to_ascii_lowercase().as_str() {
        "1" | "on" => true,
        "0" | "off" => false,
        _ => return None,
    };
    let mode = match name {
        "checkerrorlevel" => Mode::CheckErrorLevel,
        "digit" => Mode::Digit,
        "ecimplicitload" => Mode::EcImplicitLoad,
        "strictsingleton" => Mode::StrictSingleton,
        _ => return None,
    };
    Some((mode, on))
}

/// The option that an option statement can set as well.
pub(crate) fn statement(name: &str) -> Option<String> {
    key(name).filter(|key| STATEMENTS.contains(&key.as_str()))
}

/// What to tell about an option that does nothing here.
pub(super) fn notice(name: &str, value: &str) -> Result<Option<String>> {
    let Some(key) = option(name) else {
        return Ok(None);
    };
    let key = canonical(&key).to_owned();
    if ["save", "fsave", "restart"].contains(&key.as_str()) {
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
        "output" => format!("; use --lst {value}"),
        "optfile" => format!("; write m.optFile = {value}; for the model m"),
        _ => String::new(),
    };
    Ok(Some(format!(
        "The GAMS option {key}={value} has no effect in OpenGAMS{instead}"
    )))
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, run};

    #[test]
    fn both_names_of_an_option_do_the_same() {
        for (short, long) in super::SYNONYMS.iter().map(|[a, b]| (a, b)) {
            assert_eq!(super::statement(short), super::statement(long), "{short}");
        }
        for name in ["sl", "solveLink"] {
            let v = run(&Job {
                source:
                    "variable z; equation e; e.. z =g= 1; model m/all/; scalar r; r = m.solveLink;"
                        .into(),
                options: Options {
                    gams_args: Some([(name.into(), "5".into())].into()),
                    ..Default::default()
                },
            });
            assert_eq!(v["state"]["params"]["r"]["records"][0][1], 5., "{v}");
        }
    }
}
