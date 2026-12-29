//! Evaluate put expressions against a frozen cursor, then apply their
//! individual moves and writes to the selected file.
use super::text::label;
use super::{Env, Runtime};
use crate::ast::{Expr, Id, Put, PutItem, Reference};
use crate::error::{Diagnostic, Result, quoted};
use crate::put::{Action, Output, OutputValue};
mod files;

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
    fn whole(&self, id: Id, env: &Env, line: usize, low: usize, what: &str) -> Result<usize> {
        let x = self.eval(id, env)?;
        let n = x.round_ties_even();
        if !n.is_finite() || n < low as f64 || n > 32767. {
            return Err(Diagnostic::eval(line, format!("Invalid put {what} {x:?}")));
        }
        Ok(n as usize)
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
        let text = match attr.as_str() {
            "page" if name == "system" => return Ok((OutputValue::Page, attr)),
            _ if let Some(text) = self.text_value(reference, env, file.attrs["tf"])? => text,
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
                    let labels = self
                        .label_spellings(&key)
                        .into_iter()
                        .map(label)
                        .collect::<Vec<_>>()
                        .join(",");
                    format!("{original}({labels})")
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
            // A bare variable or equation is its declaration spelling,
            // formatted with the text width and justification.
            "" if args.is_empty() && self.field(name).is_some() => self.spelling(name),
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
                let path = self.put_path(filename, false, line)?;
                if kind == "ren" {
                    if self.put.get(&key, line)?.target.is_some() {
                        self.close_output(&key, line)?;
                    }
                    if let Some(f) = self.put.files.get_mut(&key) {
                        f.path = filename.into();
                        f.target = Some(path);
                    }
                } else {
                    let content = files::include(&path, filename, line)?;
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
    fn bare_field_names_use_text_formatting_and_keep_declaration_case() {
        let out = run(&Job {
            source: "Variable FR_A; FR_A.l=3.5; Equation Row; Row.. FR_A=e=1;
                     File f / /; f.nd=15; f.nw=21; put f; put fr_a FR_A.l / row /;
                     f.tw=8; f.tj=1; f.sw=1; f.sj=2; put fr_a ROW /;"
                .into(),
            ..Default::default()
        });
        assert_eq!(
            out["state"]["log"],
            json!(["FR_A    3.500000000000000", "Row", "    FR_A     Row"]),
            "{out}"
        );
        let out = run(&Job {
            source: "set i /a/; variable x(i); file f / /; put f; loop(i, put x(i));".into(),
            ..Default::default()
        });
        assert_eq!(out["error"]["kind"], "EvaluationError", "{out}");
    }

    #[test]
    fn model_status_text_distinguishes_the_error_codes() {
        assert_eq!(super::status(12., true), "12 Error Unknown");
        assert_eq!(super::status(13., true), "13 Error No Solution");
    }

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
