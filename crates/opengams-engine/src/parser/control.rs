use super::*;

impl Parser<'_> {
    fn body(&mut self, open: &Token, end: &[&str]) -> Result<Vec<Statement>> {
        let mut statements = Vec::new();
        while !end.iter().any(|t| self.at(t)) {
            if let Some(close) = end.last().filter(|e| e.starts_with("end")) {
                let t = self.peek();
                if t.kind == Kind::Name && listed("endif endloop endwhile endfor", &t.text) {
                    let expected = end
                        .iter()
                        .map(|word| quoted(word))
                        .collect::<Vec<_>>()
                        .join(" or ");
                    return Err(t.error(format!(
                        "Mismatched {}: expected {expected} to close {} (line {})",
                        quoted(&t.text),
                        quoted(&open.text.to_ascii_lowercase()),
                        open.line
                    )));
                }
                if t.is("else") || t.is("elseif") {
                    return Err(t.error(format!(
                        "Unexpected {} inside {} block (line {})",
                        quoted(&t.text),
                        quoted(&open.text.to_ascii_lowercase()),
                        open.line
                    )));
                }
                if self.end() {
                    return Err(open.error(format!(
                        "Unclosed {} block (missing {})",
                        quoted(&open.text.to_ascii_lowercase()),
                        quoted(close)
                    )));
                }
            }
            if self.end() {
                return Err(open.error(format!(
                    "Unterminated {}(...) statement",
                    open.text.to_ascii_lowercase()
                )));
            }
            if self.take(";") {
                continue;
            }
            if self.take(",") {
                continue;
            }
            let line = self.peek().line;
            let stmt = self.statement()?;
            if matches!(
                stmt,
                Statement::Acronyms(_, _)
                    | Statement::Files(_, _)
                    | Statement::Declare(_)
                    | Statement::Alias(..)
                    | Statement::Models(_)
                    | Statement::Define(_)
            ) {
                let what = if let Statement::Define(e) = &stmt {
                    format!("Equation '{}' is defined", e.head.name)
                } else {
                    "A symbol is declared".to_owned()
                };
                return Err(Diagnostic::parse(
                    line,
                    0,
                    format!(
                        "{what} inside '{}' (line {}). GAMS allows declarations and equation definitions only outside: move this statement before it",
                        open.text.to_ascii_lowercase(),
                        open.line
                    ),
                ));
            }
            statements.push(stmt);
        }
        Ok(statements)
    }

    pub(super) fn conditions(&mut self) -> Result<Vec<Id>> {
        let mut out = Vec::new();
        while let Some(c) = self.condition()? {
            out.push(c);
        }
        Ok(out)
    }

    pub(super) fn control(&mut self) -> Result<Statement> {
        let open = self.next();
        if self.nesting >= 64 {
            return Err(too_deep(open.line));
        }
        self.nesting += 1;
        let name = open.text.to_ascii_lowercase();
        let kind = match name.as_str() {
            "abort" => self.abort(&open)?,
            "break" | "continue" => {
                let conditions = self.conditions()?;
                let levels = if name == "continue" {
                    0
                } else if self.peek().kind == Kind::Number {
                    let t = self.next();
                    t.text
                        .parse::<usize>()
                        .ok()
                        .filter(|n| *n > 0)
                        .ok_or_else(|| {
                            t.error(format!(
                                "break needs a positive whole number, got {}",
                                t.text
                            ))
                        })?
                } else {
                    1
                };
                if !self.end() && !self.at(";") && !self.at(")") && !self.keyword() {
                    return Err(self.peek().error(format!(
                        "Unexpected {} after {}",
                        quoted(&self.peek().text),
                        open.text
                    )));
                }
                Control::Jump { levels, conditions }
            }
            "repeat" => {
                let enclosed = self.take("(");
                let body = self.body(&open, &["until"])?;
                self.expect("until")?;
                let condition = self.expr(0, 0)?;
                if enclosed {
                    self.take(";");
                    self.expect(")")?;
                }
                Control::Iterate(Loop::Repeat(condition), body)
            }
            _ => self.block(&open, &name)?,
        };
        self.take(";");
        self.nesting -= 1;
        Ok(Statement::Control(open.line, kind))
    }

    /// Under $onEnd a comma can separate the ordinary loop body from
    /// its domain, or two indices in "(i,j) do". Only the latter allows
    /// a guard or "do" after the matching parenthesis.
    fn end_form(&self, open: &Token) -> Result<bool> {
        if !self.source.modes(open.line).enabled("end") {
            return Ok(false);
        }
        if !self.at("(") {
            return Ok(true);
        }
        let mut depth = 0usize;
        let mut comma = false;
        for (i, t) in self.tokens.iter().enumerate().skip(self.pos) {
            if t.is("(") {
                depth += 1;
            } else if t.is(")") {
                depth -= 1;
                if depth == 0 {
                    if open.is("loop") {
                        let after = &self.tokens[i + 1];
                        if after.is("do") || after.is("$") {
                            return Ok(true);
                        }
                        if !comma {
                            return Err(open.error("Expected 'do' after loop(...) under $onEnd"));
                        }
                    }
                    return Ok(!comma);
                }
            } else if depth == 1 && t.is(",") {
                if !open.is("loop") {
                    return Ok(false);
                }
                comma = true;
            }
        }
        Ok(false)
    }

    fn block(&mut self, open: &Token, name: &str) -> Result<Control> {
        let end = self.end_form(open)?;
        let grouped = if !end {
            self.expect("(")?;
            false
        } else {
            name == "for" && self.take("(")
        };
        if name == "if" {
            let mut branches = Vec::new();
            let stop = if end { "endif" } else { ")" };
            loop {
                let cond = self.expr(0, 0)?;
                self.expect(if end { "then" } else { "," })?;
                let body = self.body(open, &["elseif", "else", stop])?;
                branches.push((cond, body));
                if !self.take("elseif") {
                    break;
                }
            }
            let has_else = self.take("else");
            let mut otherwise = if has_else {
                self.body(open, &[stop])?
            } else {
                Vec::new()
            };
            self.expect(stop)?;
            if !end && !has_else && self.take("else") {
                if self.take("(") {
                    otherwise = self.body(open, &[")"])?;
                    self.expect(")")?;
                } else {
                    otherwise.push(self.statement()?);
                }
            }
            return Ok(Control::If {
                branches,
                otherwise,
            });
        }
        let kind = match name {
            "loop" => Loop::Domain(self.expr(0, 0)?),
            "while" => Loop::While(self.expr(0, 0)?),
            "for" => {
                let var = self.name()?.text.to_ascii_lowercase();
                self.expect("=")?;
                let start = self.expr(0, 0)?;
                let dir = self.name()?;
                if !dir.is("to") && !dir.is("downto") {
                    let header = if end { "for" } else { "for(...)" };
                    return Err(dir.error(format!(
                        "Expected 'to' or 'downto' in {header} header, got {}",
                        quoted(&dir.text)
                    )));
                }
                let end = self.expr(0, 0)?;
                let step = if self.take("by") {
                    Some(self.expr(0, 0)?)
                } else {
                    None
                };
                Loop::For {
                    name: var,
                    start,
                    end,
                    step,
                    down: dir.is("downto"),
                }
            }
            _ => return Err(Diagnostic::gap(open.line, "unknown block")),
        };
        if grouped {
            self.expect(")")?;
        }
        self.expect(if end { "do" } else { "," })?;
        let close = if end {
            format!("end{name}")
        } else {
            ")".to_owned()
        };
        let body = self.body(open, &[&close])?;
        self.expect(&close)?;
        Ok(Control::Iterate(kind, body))
    }
    fn abort(&mut self, open: &Token) -> Result<Control> {
        let normal = self.take(".");
        if normal {
            let suffix = self.name()?;
            if !suffix.is("noerror") {
                return Err(suffix.error(format!(
                    "Unsupported abort suffix '.{}' (expected '.noError')",
                    suffix.text
                )));
            }
        }
        let conditions = self.conditions()?;
        if self.at("(") {
            return Err(open.error(format!(
                "abort takes names and quoted texts; a condition needs a '$' before it: {}$(...)",
                open.text
            )));
        }
        let message = if self.peek().kind == Kind::Text {
            let t = self.next();
            Some(self.program.exprs.add(t.line, Expr::Text(t.text))?)
        } else {
            None
        };
        let mut items = Vec::new();
        loop {
            let comma = self.take(",");
            if self.end() || self.at(";") || self.at(")") || !comma && self.keyword() {
                break;
            }
            items.push(self.expr(0, 0)?);
        }
        Ok(Control::Abort {
            normal,
            conditions,
            message,
            items,
        })
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};

    #[test]
    fn tuple_loop_headers_and_ordinary_calls_can_coexist() {
        let v = run(&Job{source:"$onEnd\nset i /a,b/, j /x,y/, k /1,2/; scalar n /0/;\nloop ((i,j)$(ord(i)=1),k)$(ord(k)=2) do n=n+1; endloop;\nloop (i,j) do n=n+1; endloop;\nloop(j, n=n+1;);".into(),..Job::default()});
        assert_eq!(v["state"]["params"]["n"]["records"][0][1], 8., "{v}");
    }

    #[test]
    fn end_diagnostics_identify_the_open_block_and_all_valid_terminators() {
        for (body, line, expected) in [
            (
                "if 1 then\n  x = 1;\nendloop;",
                5,
                "Mismatched 'endloop': expected 'elseif' or 'else' or 'endif' to close 'if' (line 3)",
            ),
            (
                "while x < 2 do\n  x=1;\nelse;",
                5,
                "Unexpected 'else' inside 'while' block (line 3)",
            ),
            (
                "for x = 1 to 5 do\n  x=x;",
                3,
                "Unclosed 'for' block (missing 'endfor')",
            ),
            (
                "loop (i) x=1;",
                3,
                "Expected 'do' after loop(...) under $onEnd",
            ),
        ] {
            let v = run(&Job {
                source: format!("$onEnd\nscalar x;\n{body}"),
                ..Job::default()
            });
            assert_eq!(v["error"]["line"], line, "{v}");
            assert_eq!(v["error"]["message"], expected, "{v}");
        }
    }
}
