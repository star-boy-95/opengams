//! Evaluate put expressions against a frozen cursor, then apply their
//! individual moves and writes to the selected file.
use super::{Env, Runtime};
use crate::ast::{Expr, Id, Put, PutItem, Reference, Statement};
use crate::error::{Diagnostic, Result, quoted};
use crate::put::{Action, Output, OutputValue};
use crate::source::files;
use std::path::{Path, PathBuf};

fn label(s: &str) -> String {
    if s.contains('\'') && !s.contains('"') {
        format!("\"{s}\"")
    } else {
        format!("'{}'", s.replace('\'', "''"))
    }
}
fn status(number: f64, model: bool) -> String {
    let desc = match (model, number as i32) {
        (true, 1) => "Optimal",
        (true, 2) => "Locally Optimal",
        (true, 3) => "Unbounded",
        (true, 4) => "Infeasible",
        (true, 5) => "Locally Infeasible",
        (true, 6) => "Intermediate Infeasible",
        (true, 7) => "Intermediate Nonoptimal",
        (true, 8) => "Integer Solution",
        (true, 9) => "Intermediate Non-Integer",
        (true, 10) => "Integer Infeasible",
        (true, 12) => "Error Unknown",
        (true, 13) => "Error No Solution",
        (true, 14) => "No Solution Returned",
        (true, 16) => "Solved",
        (false, 1) => "Normal Completion",
        (false, 2) => "Iteration Interrupt",
        (false, 3) => "Resource Interrupt",
        (false, 4) => "Terminated By Solver",
        (false, 5) => "Evaluation Error",
        (false, 6) => "Capability Problem",
        (false, 10) => "Internal Solver Failure",
        (false, 13) => "System Failure",
        _ => return number.to_string(),
    };
    format!("{number} {desc}")
}

impl Runtime<'_> {
    fn put_path(&self, name: &str, line: usize) -> Result<PathBuf> {
        if !self.options.allow_file_io {
            return Err(Diagnostic::eval(
                line,
                "put files are disabled in restricted/Studio mode",
            ));
        }
        let cwd =
            files::working_directory().map_err(|why| Diagnostic::eval(line, why.to_string()))?;
        let path = cwd.join(name.replace('\\', "/"));
        let outside = || {
            Diagnostic::eval(
                line,
                format!(
                    "put file {} lies outside the working and scratch directories: pass --allow-exec to permit it",
                    quoted(name)
                ),
            )
        };
        let first = path.ancestors().find(|p| p.exists()).ok_or_else(outside)?;
        let canonical = first.canonicalize().map_err(|_| outside())?;
        if !self.options.allow_exec
            && !canonical.starts_with(&cwd)
            && !self
                .source
                .scratch
                .path()
                .is_some_and(|p| canonical.starts_with(p))
            || self
                .options
                .io_root
                .as_ref()
                .is_some_and(|root| !canonical.starts_with(root))
            || path.strip_prefix(first).is_ok_and(|suffix| {
                suffix
                    .components()
                    .any(|c| matches!(c, std::path::Component::ParentDir))
            })
        {
            return Err(outside());
        }
        Ok(path)
    }
    fn open_output(&mut self, key: &str, line: usize) -> Result<()> {
        let file = self.put.get(key, line)?;
        if file.opened {
            return Ok(());
        }
        if !file.path.is_empty() {
            self.put_path(&file.path, line)?;
        }
        if let Some(f) = self.put.files.get_mut(key) {
            f.opened = true;
        }
        Ok(())
    }
    fn close_output(&mut self, key: &str, line: usize) -> Result<()> {
        let Some(f) = self.put.files.get_mut(key) else {
            return Err(Diagnostic::eval(line, format!("Unknown put file '{key}'")));
        };
        let name = f.path.clone();
        let append = f.attrs["ap"] != 0;
        let content = f.finish(line)?;
        if name.is_empty() {
            self.log.extend(content.lines().map(String::from));
            return Ok(());
        }
        let path = self.put_path(&name, line)?;
        let write = || -> std::io::Result<()> {
            if append && path.is_file() {
                let old = std::fs::metadata(&path)?.len();
                if old > 128 * 1024 * 1024 {
                    return Err(std::io::Error::other("put append limit"));
                }
                let mut bytes = std::fs::read(&path)?;
                bytes.extend_from_slice(content.as_bytes());
                files::atomic_write(&path, &bytes)
            } else {
                files::atomic_write(&path, content.as_bytes())
            }
        };
        write().map_err(|why| {
            let text = why.to_string();
            let reason = text.split(" (os error ").next().unwrap_or(&text);
            Diagnostic::eval(
                line,
                format!("Cannot write put file {}: {reason}", quoted(&name)),
            )
        })
    }
    pub(super) fn close_outputs(&mut self) -> Result<()> {
        for stmt in &self.program.statements {
            if let Statement::Files(_, specs) = stmt {
                for spec in specs {
                    if self.put.files.get(&spec.name).is_some_and(|f| f.opened) {
                        self.close_output(&spec.name, self.put.last_line)?;
                    }
                }
            }
        }
        Ok(())
    }

    fn whole(&self, id: Id, env: &Env, line: usize, low: usize, what: &str) -> Result<usize> {
        let x = self.eval(id, env)?;
        let n = x.round_ties_even();
        if !n.is_finite() || n < low as f64 || n > 32767. {
            return Err(Diagnostic::eval(line, format!("Invalid put {what} {x:?}")));
        }
        Ok(n as usize)
    }
    pub(crate) fn symbol_text(&self, name: &str) -> Option<&str> {
        self.set(name)
            .map(|s| s.description.as_str())
            .or_else(|| self.params.get(name).map(|p| p.description.as_str()))
            .or_else(|| self.field(name).map(|f| f.description.as_str()))
            .or_else(|| self.models.list.get(name).map(|m| m.description.as_str()))
            .or_else(|| {
                self.program.statements.iter().find_map(|s| {
                    if let Statement::Files(_, files) = s {
                        files
                            .iter()
                            .find(|f| f.name == name)
                            .map(|f| f.description.as_str())
                    } else {
                        None
                    }
                })
            })
    }

    fn put_value<'i>(&'i self, id: Id, env: &Env, file: &Output) -> Result<(OutputValue, &'i str)> {
        let number = || -> Result<(OutputValue, &'static str)> {
            let value = self.eval(id, env)?;
            if (1e301..f64::INFINITY).contains(&value)
                && let Some(name) = self
                    .program
                    .acronyms
                    .get(((value / 1e301).round_ties_even() as usize).saturating_sub(1))
            {
                return Ok((OutputValue::Text(name.clone()), "set"));
            }
            Ok((OutputValue::Number(value), ""))
        };
        let reference = match &self.program.exprs[id].expr {
            Expr::Text(s) => return Ok((OutputValue::Text(s.clone()), "")),
            Expr::Ref(r) => r,
            _ => return number(),
        };
        let Reference {
            name,
            attr,
            args,
            line,
        } = reference;
        let line = *line;
        let description = || {
            self.symbol_text(name)
                .ok_or_else(|| Diagnostic::eval(line, format!("Undeclared symbol '{name}'")))
        };
        let spelling = |key: &[u32]| {
            key.iter()
                .map(|&n| self.labels.spelling[n as usize].as_str())
                .collect::<Vec<_>>()
        };
        let text = match attr.as_str() {
            "page" if name == "system" => return Ok((OutputValue::Page, attr)),
            _ if name == "system" => return Err(Diagnostic::gap(line, format!("system.{attr}"))),
            "ts" => description()?.to_string(),
            "tn" => {
                description()?;
                let key = self.key(args, env)?.unwrap_or_default();
                let dim = self
                    .meta(self.root(name))
                    .map_or(0, |(_, d)| self.dimension(d));
                if dim > 0 && dim != key.len() {
                    return Err(Diagnostic::eval(
                        line,
                        format!("{name}.tn expects {dim} index(es), got {}", key.len()),
                    ));
                }
                let original = self.program.names.get(name).unwrap_or(name);
                if key.is_empty() {
                    original.clone()
                } else {
                    let labels = spelling(&key)
                        .into_iter()
                        .map(label)
                        .collect::<Vec<_>>()
                        .join(",");
                    format!("{original}({labels})")
                }
            }
            "tl" | "te" => {
                let Some(set) = self.set(name) else {
                    return Err(Diagnostic::eval(
                        line,
                        format!("{name}.{attr}: '{name}' is not a set"),
                    ));
                };
                let key = if args.is_empty() {
                    self.bound(reference, env)
                        .map_err(|_| {
                            Diagnostic::eval(
                                line,
                                format!(
                                    "{name}.{attr}: index '{name}' is not currently controlled"
                                ),
                            )
                        })?
                        .cloned()
                } else {
                    self.key(args, env)?
                };
                let Some(key) = key else {
                    return Ok((OutputValue::Text(String::new()), attr));
                };
                let text = set.elements.get(&key);
                let fill = file.attrs["tf"];
                if attr == "tl" {
                    spelling(&key).join(".")
                } else if fill == 0
                    || fill < 3 && text.is_some_and(|s| !s.is_empty())
                    || fill == 1 && !args.is_empty() && text.is_none()
                {
                    text.cloned().unwrap_or_default()
                } else if fill <= 3 {
                    spelling(&key).join(".")
                } else {
                    let values = spelling(&key);
                    if args.is_empty() {
                        label(&values.join("."))
                    } else {
                        values
                            .into_iter()
                            .map(label)
                            .collect::<Vec<_>>()
                            .join(match fill {
                                4 => ",",
                                5 => ".",
                                _ => " ",
                            })
                    }
                }
            }
            "tmodstat" | "tsolstat" if self.models.list.contains_key(name) => {
                let model = attr == "tmodstat";
                let r = Reference {
                    name: name.clone(),
                    attr: if model { "modelstat" } else { "solvestat" }.into(),
                    args: vec![],
                    line,
                };
                status(self.model_value(&r)?, model)
            }
            "" if self.set(name).is_some() && !args.is_empty() => {
                let s = if self.condition(id, env)? {
                    "YES"
                } else {
                    "NO"
                };
                return Ok((OutputValue::Text(s.into()), "set"));
            }
            _ => return number(),
        };
        Ok((OutputValue::Text(text), attr))
    }

    fn action(&self, item: &PutItem, f: &Output, env: &Env, line: usize) -> Result<Action> {
        Ok(match item {
            PutItem::Newline => Action::Break,
            PutItem::At(i) => Action::Column(self.whole(*i, env, line, 1, "cursor position")?),
            PutItem::Row(i) => Action::Row(self.whole(*i, env, line, 1, "cursor position")?),
            PutItem::Value {
                expr,
                width,
                decimals,
                justify,
            } => {
                let width = width
                    .map(|i| self.whole(i, env, line, 0, "field width"))
                    .transpose()?;
                let decimals = decimals
                    .map(|i| self.whole(i, env, line, 0, "number of decimals"))
                    .transpose()?;
                let (v, attr) = self.put_value(*expr, env, f)?;
                Action::Write(f.format(v, attr, width, decimals, justify, line)?)
            }
        })
    }
    pub(super) fn put_statement(&mut self, p: &Put, env: &Env) -> Result<()> {
        if self.options.check_only {
            return Ok(());
        }
        if let Some(lines) = self.source.put_blocks.get(&p.line) {
            let key = self.put.select("", p.line)?;
            self.open_output(&key, p.line)?;
            if let Some(f) = self.put.files.get_mut(&key) {
                f.block(lines, p.line)?;
            }
            return Ok(());
        }
        for &id in &p.conditions {
            if !self.condition(id, env)? {
                return Ok(());
            }
        }
        self.put.last_line = p.line;
        for f in self.put.files.values_mut() {
            f.freeze(true);
        }
        let result = if let Some(command) = p.utility {
            self.put_utility(p, command, env)
        } else {
            self.write_groups(p, env)
        };
        for f in self.put.files.values_mut() {
            f.freeze(false);
        }
        result
    }
    fn write_groups(&mut self, p: &Put, env: &Env) -> Result<()> {
        let line = p.line;
        let empty = [(String::new(), vec![])];
        let groups = if p.groups.is_empty() {
            &empty[..]
        } else {
            &p.groups
        };
        for (name, items) in groups {
            let key = self.put.select(name, line)?;
            self.open_output(&key, line)?;
            if p.action == "putclear"
                && let Some(f) = self.put.files.get_mut(&key)
            {
                f.clear();
            }
            for item in items {
                let action = self.action(item, self.put.get(&key, line)?, env, line)?;
                if let Some(f) = self.put.files.get_mut(&key) {
                    f.act(&p.action, action, line)?;
                }
            }
        }
        let key = self.put.current.clone();
        match p.action.as_str() {
            "putclose" => self.close_output(&key, line)?,
            "putpage" => {
                if let Some(f) = self.put.files.get_mut(&key) {
                    f.page(line)?;
                }
            }
            _ => {}
        }
        Ok(())
    }

    fn put_utility(&mut self, p: &Put, command: Id, env: &Env) -> Result<()> {
        let line = p.line;
        let Some((name, items)) = p.groups.first() else {
            return Err(Diagnostic::eval(
                line,
                "put_utility needs a command such as 'log'",
            ));
        };
        if !name.is_empty() {
            self.put.select(name, line)?;
        }
        let mut pieces = items.split(|item| matches!(item, PutItem::Newline));
        let mut commands = vec![command];
        loop {
            let Some(args) = pieces.next() else {
                if commands.is_empty() {
                    break;
                }
                return Err(Diagnostic::eval(
                    line,
                    "put_utility command without '/' and arguments",
                ));
            };
            let mut f = Output::scratch(self.put.files.get(&self.put.current));
            let mut kind = String::new();
            for id in commands {
                if let OutputValue::Text(text) = self.put_value(id, env, &f)?.0 {
                    kind.push_str(&text);
                }
            }
            let kind = kind.trim().to_ascii_lowercase();
            if kind.is_empty() {
                return Err(Diagnostic::eval(
                    line,
                    "put_utility needs a command such as 'log'",
                ));
            }
            for item in args {
                let action = self.action(item, &f, env, line)?;
                f.act("put", action, line)?;
            }
            self.utility(&kind, f.argument(), line)?;
            let Some(next) = pieces.next() else {
                break;
            };
            commands = next
                .iter()
                .filter_map(|item| item.expressions()[0])
                .collect();
        }
        Ok(())
    }
    fn utility(&mut self, kind: &str, text: String, line: usize) -> Result<()> {
        match kind {
            "log" | "msg" | "msglog" => self.log.push(text),
            "gdxin" => self.put.gdxin = text.trim().into(),
            "gdxout" => self.put.gdxout = text.trim().into(),
            "ren" | "inc" => {
                let key = self.put.select("", line)?;
                let filename = text.trim();
                if filename.is_empty() {
                    return Err(Diagnostic::eval(
                        line,
                        format!("put_utility '{kind}' needs a file name"),
                    ));
                }
                let path = self.put_path(filename, line)?;
                if kind == "ren" {
                    if self.put.get(&key, line)?.opened {
                        self.close_output(&key, line)?;
                    }
                    if let Some(f) = self.put.files.get_mut(&key) {
                        f.path = filename.into();
                        f.opened = true;
                    }
                } else {
                    let base = Path::new(filename)
                        .file_name()
                        .and_then(|s| s.to_str())
                        .unwrap_or(filename);
                    let read = || -> std::io::Result<String> {
                        let file = std::fs::File::open(&path)?;
                        if file.metadata()?.len() > 128 * 1024 * 1024 {
                            return Err(std::io::Error::other("put include limit"));
                        }
                        std::io::read_to_string(file)
                    };
                    let content = read().map_err(|why| {
                        Diagnostic::eval(line, format!("Cannot include {}: {why}", quoted(base)))
                    })?;
                    self.open_output(&key, line)?;
                    if let Some(f) = self.put.files.get_mut(&key) {
                        f.include(&content, line)?;
                    }
                }
            }
            "exec" | "exec.async" | "shell" | "exec.checkerrorlevel" | "shell.checkerrorlevel" => {
                self.execute_command(
                    line,
                    &format!("put_utility '{kind}'"),
                    &text,
                    kind.ends_with("checkerrorlevel"),
                    kind != "exec.async",
                )?;
            }
            _ => {
                return Err(Diagnostic::new(
                    "NotSupportedError",
                    line,
                    0,
                    format!("put_utility {} is not supported", quoted(kind)),
                ));
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn text_values_cursors_and_utility() {
        let src = "set i /One 'first', Two/; File f / /; put f; loop(i,put i.tl:0 ':' i.te:0 @12 ord(i):0:0 /;); putclose; put_utility 'log' / 'a ' 3:0:1;";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(
            out["state"]["log"],
            json!(["One:first  1", "Two:Two    2", "a 3.0"]),
            "{out}"
        );
    }
    #[test]
    fn no_external_commands() {
        let out = run(&Job {
            source: "put_utility 'exec' / 'example';".into(),
            ..Default::default()
        });
        assert!(
            out["error"]["message"]
                .as_str()
                .is_some_and(|s| s.contains("disabled by default"))
        );
    }
}
