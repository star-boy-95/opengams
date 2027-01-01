//! Optional host boundary for embedded sections. Both the permission to
//! execute and an explicit, per-job host are required. The interpreter
//! never starts a subprocess or dynamically loads code for a source job.
mod dimensions;
mod jobs;
use crate::arithmetic::{number, read_number};
use crate::ast::{Control, Labels, LoadItem, Setting, Statement};
use crate::error::{Diagnostic, Result, quoted};
use crate::gdx::{self, Kind, Symbol, Value as Record};
use crate::runtime::Runtime;
use crate::source::Mode;
use dimensions::Dimensions;
pub(crate) use jobs::Jobs;
use serde_json::{Value, json};
use std::cell::OnceCell;
use std::collections::BTreeMap;

pub trait Host: std::fmt::Debug {
    /// The host may ask for individual symbols while handling the request.
    /// No callback outlives the job, and its symbol view is read-only.
    fn invoke(
        &self,
        request: &Value,
        lookup: &dyn Fn(&str, bool) -> Value,
    ) -> std::result::Result<Value, String>;
}

#[derive(Debug)]
pub(crate) struct Block {
    pub line: usize,
    pub language: String,
    pub arguments: String,
    pub body: String,
    pub outputs: Vec<LoadItem>,
    pub pause: bool,
    pub compile: bool,
}
impl Block {
    pub fn what(&self) -> &'static str {
        if self.language.eq_ignore_ascii_case("connect") {
            "Connect"
        } else if self.compile {
            "$offEmbeddedCode"
        } else {
            "embeddedCode"
        }
    }
}

pub(crate) struct Reply {
    pub writes: Vec<Write>,
    pub labels: Vec<String>,
    pub env: BTreeMap<String, Option<String>>,
    pub log: Vec<String>,
}
pub(crate) struct Write {
    pub name: String,
    /// The symbol before a Connect writer gave it a new name.
    pub source: String,
    pub symbol: Symbol,
    pub replace: Option<bool>,
    pub strict: Option<bool>,
}

fn decode(value: Value) -> Option<Reply> {
    let log = serde_json::from_value(value.get("log")?.clone()).ok()?;
    let env = serde_json::from_value(value.get("env")?.clone()).ok()?;
    let mut labels = Labels::default();
    let mut writes = Vec::new();
    for write in value.get("writes")?.as_array()? {
        let name = write.get("target")?.as_str()?.to_owned();
        let kind = match write.get("kind")?.as_str()? {
            "set" => Kind::Set,
            "par" => Kind::Parameter,
            "var" => Kind::Variable,
            "equ" => Kind::Equation,
            _ => return None,
        };
        let dim = write.get("dim")?.as_u64()?;
        if dim > 20 || dim == 0 && kind == Kind::Set {
            return None;
        }
        let mut symbol = Symbol::new(&name, kind, vec!["*".into(); dim as usize]);
        symbol.subtype = write.get("subtype")?.as_str()?.into();
        for row in write.get("records")?.as_array()? {
            let key = row.get(0)?.as_array()?;
            if key.len() != dim as usize {
                return None;
            }
            let key = key
                .iter()
                .map(|s| s.as_str().map(|k| labels.intern(k)))
                .collect::<Option<Vec<_>>>()?;
            let value = row.get(1)?;
            let record = match kind {
                Kind::Set => Record::Text(value.as_str()?.to_owned()),
                Kind::Parameter => Record::Number(read_number(value)?),
                Kind::Variable | Kind::Equation => {
                    let data = value
                        .as_array()?
                        .iter()
                        .map(read_number)
                        .collect::<Option<Vec<_>>>()?;
                    Record::Fields(data.try_into().ok()?)
                }
                Kind::Alias => return None,
            };
            symbol.records.push((key, record));
        }
        let replace = write.get("replace").and_then(Value::as_bool);
        let strict = write.get("strict").and_then(Value::as_bool);
        let source = match write.get("source") {
            Some(source) => source.as_str()?.to_owned(),
            None => name.clone(),
        };
        writes.push(Write {
            name,
            source,
            symbol,
            replace,
            strict,
        });
    }
    Some(Reply {
        writes,
        labels: labels.spelling,
        env,
        log,
    })
}

pub(crate) fn external_disabled(what: &str) -> String {
    format!(
        "{what} runs external code and is disabled by default: pass --allow-exec (allow_exec=True) to permit it. It is never available in Studio"
    )
}

fn command_reply(
    options: &crate::Options,
    line: usize,
    request: &Value,
    fail: &dyn Fn(String) -> Diagnostic,
) -> Result<Value> {
    let host = options
        .host
        .as_ref()
        .ok_or_else(|| Diagnostic::gap(line, "external commands require the host"))?;
    options.undo.finish();
    let reply = host
        .invoke(request, &|_, _| Value::Null)
        .map_err(|why| Diagnostic::gap(line, why))?;
    if let Some(reason) = reply["unsupported"].as_str() {
        return Err(Diagnostic::gap(line, reason));
    }
    if let Some(reason) = reply["error"].as_str() {
        if reply["kind"] == "NotSupportedError" {
            return Err(Diagnostic::new("NotSupportedError", line, 0, reason));
        }
        return Err(fail(reason.into()));
    }
    Ok(reply)
}

/// Programs of a GAMS system that other systems do not have.
/// The shell answers 127 if it does not find the program.
pub(crate) fn utility(status: i32, command: &str) -> Option<&'static str> {
    if status != 127 {
        return None;
    }
    let name = command.trim_start_matches(['=', '"']).to_ascii_lowercase();
    let name = name.split_whitespace().next()?.trim_end_matches(".exe");
    Some(match name {
        "xls2gms" => {
            "xls2gms is no part of OpenGAMS. Read the workbook with $call gdxxrw or with PandasExcelReader in embedded Connect code"
        }
        "cholesky" | "eigenvalue" | "eigenvector" => {
            "The matrix programs of GAMS are no part of OpenGAMS, except invert. Use embedded Python code with numpy.linalg"
        }
        "invert" => {
            "At compile time invert is not available. Use execute 'invert ...' or executeTool 'linalg.invert i a inva'"
        }
        "gdx2xls" | "gdxviewer" | "gdxmerge" | "mdb2gms" | "sql2gms" => {
            "This program is no part of OpenGAMS. Use embedded Connect or Python code"
        }
        _ => return None,
    })
}

pub(crate) fn command(
    options: &crate::Options,
    env: &BTreeMap<String, Option<String>>,
    line: usize,
    what: &str,
    text: &str,
    check: bool,
) -> Result<(i32, Option<String>)> {
    let compile = what == "$call";
    let fail = |why: String| {
        if compile {
            Diagnostic::lex(line, 1, why)
        } else {
            Diagnostic::eval(line, why)
        }
    };
    if !options.allow_exec || !options.allow_file_io {
        return Err(fail(external_disabled(what)));
    }
    if !compile && options.check_only {
        return Ok((0, None));
    }
    let request = json!({"command":text,"compile":compile,"env":env});
    let reply = command_reply(options, line, &request, &fail)?;
    let status = reply["code"]
        .as_i64()
        .and_then(|n| i32::try_from(n).ok())
        .ok_or_else(|| Diagnostic::gap(line, "invalid host return code"))?;
    if status != 0 && check {
        return Err(fail(format!(
            "{what} failed with return code {status}: {text}"
        )));
    }
    let output = reply["output"]
        .as_str()
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    Ok((status, output))
}

impl Runtime<'_> {
    /// executeTool names a GAMS utility. It must never dispatch arbitrary
    /// text to the host. A request to open a local file can be skipped.
    pub(crate) fn tool(&mut self, line: usize, command: &str, check: bool) -> Result<()> {
        let name = command.split_whitespace().next().unwrap_or_default();
        let message = format!(
            "the GAMS tool {} is not available in OpenGAMS",
            crate::error::quoted(name)
        );
        if !name.eq_ignore_ascii_case("win32.shellexecute") {
            let name = name.to_ascii_lowercase();
            let instead = match name.rsplit('.').next().unwrap_or_default() {
                "cholesky" | "eigenvalue" | "eigenvector" | "ols" => {
                    ". Use embedded Python code with numpy.linalg"
                }
                "csvread" | "csvwrite" | "xlsread" | "xlswrite" | "xlstalk" | "sqlitewrite"
                | "sqliteread" | "exceldump" => {
                    ". Use embedded Connect code, which reads and writes such files"
                }
                _ => "",
            };
            return Err(Diagnostic::new(
                "NotSupportedError",
                line,
                0,
                format!("executeTool: {message}{instead}"),
            ));
        }
        if self.check_only {
            return Ok(());
        }
        self.errorlevel.set(1);
        if check {
            return Err(Diagnostic::eval(
                line,
                format!("executeTool failed: {message}"),
            ));
        }
        self.log
            .keep(format!("executeTool: {message} and was left out"), true);
        Ok(())
    }

    pub(crate) fn execute_command(
        &mut self,
        line: usize,
        what: &str,
        command: &str,
        check: bool,
        wait: bool,
    ) -> Result<()> {
        if !wait && self.options.allow_exec && self.options.allow_file_io && !self.check_only {
            return self.start_command(line, command);
        }
        let check = check
            || self
                .settings
                .get("checkerrorlevel")
                .is_some_and(|x| *x != 0.);
        let (status, log) =
            crate::host::command(self.options, &self.env, line, what, command, check)?;
        self.errorlevel.set(status);
        self.log.extend(log);
        if let Some(hint) = utility(status, command) {
            self.log.keep(hint.into(), true);
        }
        Ok(())
    }

    fn host_symbol(
        &self,
        name: &str,
        records: bool,
        compile: bool,
        hints: Option<&OnceCell<Dimensions>>,
    ) -> Value {
        let name = name.to_ascii_lowercase();
        let root = self.root(&name);
        let spelled = |n: &str| {
            self.program
                .names
                .get(n)
                .cloned()
                .unwrap_or_else(|| n.into())
        };
        let shown = |key: &str| {
            if compile {
                spelled(key)
            } else {
                key.to_owned()
            }
        };
        if self.aliases.contains_key(&name) {
            if compile && root == "*" {
                return Value::Null;
            }
            return json!({"name":shown(&name),"kind":"alias","dim":1,"alias_of":shown(root),"domain":[],"records":[]});
        }
        let Some((kind, domain)) = self.meta(&name) else {
            return Value::Null;
        };
        let (mut dim, subtype) = if let Some(s) = self.sets.get(&name) {
            (s.dim.max(1), if s.singleton { "singleton" } else { "" })
        } else {
            (
                self.dimension(domain),
                self.field(&name).map_or("", |f| f.kind.as_str()),
            )
        };
        let mut open = self.open_dimension(&name);
        if open
            && let Some(hints) = hints
            && let Some(stated) = hints
                .get_or_init(|| Dimensions::inspect(self))
                .for_host(&name)
        {
            dim = stated;
            open = false;
        }
        let ty = match kind {
            Kind::Parameter => "par",
            Kind::Variable => "var",
            Kind::Equation => "equ",
            _ => "set",
        };
        let domains = if domain.len() == dim {
            domain.to_vec()
        } else {
            vec!["*".into(); dim]
        };
        let mut data = Vec::new();
        if records {
            let Ok(out) = self.export(&[LoadItem::same(&name)], false, compile) else {
                return Value::Null;
            };
            if let Some(symbol) = out.symbols.first() {
                for (key, value) in &symbol.records {
                    let labels = key
                        .iter()
                        .map(|&k| &out.labels[k as usize])
                        .collect::<Vec<_>>();
                    let cell = match value {
                        Record::Text(s) => json!(s),
                        Record::Number(x) => number(*x),
                        Record::Fields(f) => json!(f.map(number)),
                    };
                    data.push(json!([labels, cell]));
                }
            }
        }
        json!({"name":shown(&name),"kind":ty,"dim":dim,"open_dim":open,"domain":domains,"text":self.symbol_text(&name).unwrap_or(""),"subtype":subtype,"records":data})
    }
    pub(crate) fn hosted(
        &self,
        block: &Block,
        env: &BTreeMap<String, Option<String>>,
    ) -> Result<Reply> {
        let line = block.line;
        let compile = block.compile;
        let fail = |msg: String| {
            if compile {
                Diagnostic::lex(line, 1, msg)
            } else {
                Diagnostic::eval(line, msg)
            }
        };
        if !self.options.allow_exec || !self.options.allow_file_io {
            return Err(fail(external_disabled(if compile {
                "$onembeddedcode"
            } else {
                "embeddedCode"
            })));
        }
        let host = self
            .options
            .host
            .as_ref()
            .ok_or_else(|| Diagnostic::gap(line, "embedded section requires a trusted host"))?;
        let names = self
            .symbols_in_order(compile)
            .into_iter()
            .map(|item| {
                if compile {
                    self.program
                        .names
                        .get(&item.target)
                        .cloned()
                        .unwrap_or(item.target)
                } else {
                    item.target
                }
            })
            .collect::<Vec<_>>();
        let modes = self.source.modes(line);
        let python = !block.language.eq_ignore_ascii_case("connect");
        // A Connect writer chooses its own targets. The compiler checks
        // the list on $offEmbeddedCode against the returned writes.
        let outputs = if compile && !python {
            &[][..]
        } else {
            &block.outputs
        };
        let request = json!({
            "language":block.language,"arguments":block.arguments,"body":block.body,"compile":compile,"pause":block.pause,
            "outputs":outputs,"env":env,"names":names,
            "implicit":if compile{modes.has(Mode::EcImplicitLoad)}else{self.settings.get("ecimplicitload").copied()!=Some(0.)},
            "default_merge":if !compile{"merge"}else if modes.has(Mode::MultiR){"replace"}else if modes.has(Mode::Multi){"merge"}else{""},
            "labels":(!compile).then_some(&self.labels.folded)
        });
        let hints = OnceCell::new();
        self.options.undo.finish();
        let value = host
            .invoke(&request, &|name, records| {
                self.host_symbol(name, records, compile, python.then_some(&hints))
            })
            .map_err(|why| Diagnostic::gap(line, why))?;
        if hints.get().is_some_and(Dimensions::too_wide) {
            return Err(Diagnostic::gap(line, "expanded dimension exceeds 20"));
        }
        if let Some(message) = value.get("unsupported").and_then(Value::as_str) {
            return Err(Diagnostic::gap(line, message));
        }
        if let Some(message) = value.get("error").and_then(Value::as_str) {
            let mut err = fail(message.into());
            if value.get("kind").and_then(Value::as_str) == Some("NotSupportedError") {
                err.kind = "NotSupportedError";
                err.col = 0;
            }
            err.line = err
                .line
                .saturating_add(value.get("offset").and_then(Value::as_u64).unwrap_or(0) as usize);
            return Err(err);
        }
        let reply = decode(value).ok_or_else(|| Diagnostic::gap(line, "invalid host response"))?;
        if python
            && reply
                .writes
                .iter()
                .any(|write| self.open_dimension(self.root(&write.name.to_ascii_lowercase())))
        {
            hints
                .get_or_init(|| Dimensions::inspect(self))
                .validate(self, &reply, compile)
                .map_err(fail)?;
        }
        Ok(reply)
    }
}

impl Reply {
    pub fn items(&self) -> Vec<LoadItem> {
        self.writes
            .iter()
            .enumerate()
            .map(|(i, write)| {
                let mut item = LoadItem::same(&write.name);
                item.source = i.to_string();
                item
            })
            .collect()
    }
    pub fn take(
        &mut self,
        item: &LoadItem,
        kind: Kind,
        dim: Option<usize>,
    ) -> gdx::FileResult<Write> {
        let Some(write) = item
            .source
            .parse::<usize>()
            .ok()
            .and_then(|n| self.writes.get_mut(n))
        else {
            return Err("missing host data".into());
        };
        if write.symbol.kind != kind {
            return Err(format!(
                "'{}' is a {}, but the loaded '{}' is a {}",
                item.target,
                kind.name(),
                write.source,
                write.symbol.kind.name()
            ));
        }
        if let Some(dim) = dim
            && write.symbol.domain.len() != dim
        {
            return Err(format!(
                "'{}' has {dim} dimension(s), but the loaded '{}' has {}",
                item.target,
                write.source,
                write.symbol.domain.len()
            ));
        }
        let symbol = std::mem::replace(&mut write.symbol, Symbol::new("", kind, vec![]));
        Ok(Write {
            name: write.name.clone(),
            source: write.source.clone(),
            symbol,
            replace: write.replace,
            strict: write.strict,
        })
    }
}

/// Refuse a program that names a solver of the host beside a command. Once
/// the command has run, the host could not start the program again.
pub(crate) fn needed(statements: &[Statement], options: &crate::Options) -> Result<()> {
    struct Seen<'a> {
        solvers: &'a [String],
        command: bool,
        solver: Option<(usize, &'a str)>,
    }
    fn walk<'a>(statements: &'a [Statement], seen: &mut Seen<'a>) {
        for s in statements {
            match s {
                Statement::Command { .. } | Statement::Tool { .. } | Statement::Embedded(_) => {
                    seen.command = true;
                }
                Statement::Put(put) => seen.command |= put.utility.is_some(),
                Statement::Options(line, settings) => {
                    for (_, value) in settings {
                        if let Setting::Text(name) = value
                            && seen.solvers.iter().any(|n| n.eq_ignore_ascii_case(name))
                        {
                            seen.solver.get_or_insert((*line, name));
                        }
                    }
                }
                Statement::Control(_, Control::Iterate(_, body)) => walk(body, seen),
                Statement::Control(
                    _,
                    Control::If {
                        branches,
                        otherwise,
                    },
                ) => {
                    for (_, body) in branches {
                        walk(body, seen);
                    }
                    walk(otherwise, seen);
                }
                _ => (),
            }
        }
    }
    if !options.host_can_run || options.host_solvers.is_empty() || !options.undo.possible() {
        return Ok(());
    }
    let mut seen = Seen {
        solvers: &options.host_solvers,
        command: false,
        solver: None,
    };
    walk(statements, &mut seen);
    match seen.solver.filter(|_| seen.command) {
        Some((line, name)) => Err(Diagnostic::missing(
            line,
            format!("solver {}", quoted(name)),
        )),
        None => Ok(()),
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn tool_failures_do_not_require_or_invoke_a_host() {
        let run = |source: &str| {
            crate::run(&crate::Job {
                source: source.into(),
                ..Default::default()
            })
        };
        let out = run(
            "scalar executeTool; executeTool=3; executeTool 'win32.ShellExecute doc'; executeTool=executeTool+errorLevel;",
        );
        assert!(out["state"].is_object(), "{out}");
        assert_eq!(
            out["state"]["log"][0],
            "executeTool: the GAMS tool 'win32.ShellExecute' is not available in OpenGAMS and was left out"
        );
        let error = |s: &str| run(s)["error"]["kind"].clone();
        assert_eq!(error("executeTool 'csvread file';"), "NotSupportedError");
        assert_eq!(
            error("executeTool.checkErrorLevel 'win32.ShellExecute file';"),
            "EvaluationError"
        );
        assert_eq!(
            error("executeTool.async 'win32.ShellExecute file';"),
            "ParseError"
        );
    }

    use super::*;
    #[test]
    fn scanner_and_runtime_have_distinct_symbol_orders() {
        let job = crate::Job {
            source: "set i/a/;scalar q;alias(i,k);set j/a/;alias(*,u);".into(),
            ..Default::default()
        };
        let src = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.install_declarations().unwrap();
        let names = |compile| {
            rt.symbols_in_order(compile)
                .into_iter()
                .map(|s| s.target)
                .collect::<Vec<_>>()
        };
        assert_eq!(names(true), ["i", "q", "k", "j"]);
        assert_eq!(names(false), ["i", "j", "k", "u", "q"]);
        assert!(rt.host_symbol("u", false, true, None).is_null());
        assert_eq!(rt.host_symbol("u", false, false, None)["alias_of"], "*");
    }

    #[test]
    fn compile_outputs_report_the_closing_directive_separately_from_data_errors() {
        #[derive(Debug)]
        struct TestHost(Value);
        impl Host for TestHost {
            fn invoke(
                &self,
                _: &Value,
                _: &dyn Fn(&str, bool) -> Value,
            ) -> std::result::Result<Value, String> {
                Ok(json!({"writes":self.0, "log":[], "env":{}}))
            }
        }
        let check = |writes| {
            let result = crate::run(&crate::Job {
                source: "parameter q /1/;\n$onEmbeddedCode Connect:\n\n$offEmbeddedCode q".into(),
                options: crate::Options {
                    allow_exec: true,
                    host: Some(std::rc::Rc::new(TestHost(writes))),
                    ..Default::default()
                },
            });
            result["error"].clone()
        };
        let missing = check(json!([]));
        assert_eq!(missing["line"], 4, "{missing}");
        assert_eq!(
            missing["message"],
            "'q' is listed after the Connect code, but no GAMSWriter wrote it"
        );
        let duplicate =
            check(json!([{"target":"q","kind":"par","dim":0,"subtype":"","records":[[[], 2]]}]));
        assert_eq!(duplicate["line"], 4, "{duplicate}");
        let wrong_kind =
            check(json!([{"target":"q","kind":"set","dim":1,"subtype":"","records":[]}]));
        assert_eq!(wrong_kind["line"], 2, "{wrong_kind}");
    }

    #[test]
    fn permission_is_separate_from_host_registration() {
        let mut job = crate::Job {
            source: "$onembeddedcode Python:\n$offembeddedcode".into(),
            ..Default::default()
        };
        let result = crate::run(&job);
        assert_eq!(result["error"]["kind"], "LexError");
        job.options.allow_exec = true;
        let result = crate::run(&job);
        assert_eq!(result["unsupported"]["line"], 1);
        job.options.allow_file_io = false;
        let result = crate::run(&job);
        assert_eq!(result["error"]["kind"], "LexError");
    }
    #[test]
    fn host_record_validation() {
        let msg = json!({"log":[],"env":{},"writes":[{"target":"p","kind":"par","dim":1,"subtype":"","records":[[["A"],"EPS"]]}]});
        let mut out = decode(msg.clone()).unwrap();
        let i = out.items();
        let write = out.take(&i[0], Kind::Parameter, Some(1)).unwrap();
        assert!(matches!(write.symbol.records[0].1,Record::Number(v) if v.is_sign_negative()));
        let mut bad = msg;
        bad["writes"][0]["dim"] = json!(0);
        assert!(decode(bad).is_none());
    }
}
