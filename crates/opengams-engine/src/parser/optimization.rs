//! Equation definitions, model lists, solve clauses and run options.
use super::model_list;
use super::{Kind, Parser, listed};
use crate::ast::*;
use crate::error::{Diagnostic, Result, quoted};

impl Parser<'_> {
    pub(super) fn definition(
        &mut self,
        head: Reference,
        condition: Option<Id>,
    ) -> Result<Statement> {
        let start = self.pos;
        let left = self.expr(0, 0)?;
        let token = self.next();
        let relation = match token.text.to_ascii_lowercase().as_str() {
            "=e=" => "e",
            "=l=" => "l",
            "=g=" => "g",
            "=n=" => "n",
            _ => {
                if let Some(bad) = self.tokens[start..self.pos]
                    .windows(3)
                    .find(|w| w[0].is("=") && w[1].is("ee") && w[2].is("="))
                {
                    return Err(
                        bad[0].error("Unknown equation relation =ee=. Use =e= for equality.")
                    );
                }
                return Err(token.error(format!(
                    "Expected equation relation (=e=, =l=, =g=, =n=), got {}",
                    quoted(&token.text)
                )));
            }
        };
        let right = self.expr(0, 0)?;
        self.take(";");
        Ok(Statement::Define(Equation {
            head,
            condition,
            left,
            right,
            relation,
        }))
    }
    pub(super) fn model(&mut self) -> Result<Statement> {
        let kw = self.next();
        let mut items = Vec::new();
        while !self.at(";") && !self.end() && (items.is_empty() || !self.keyword()) {
            if self.take(",") {
                continue;
            }
            let line = self.peek().line;
            let name = self.declare_name()?;
            let description = self.description()?;
            let data = if self.take("/") {
                let start = self.prev().end;
                while !self.at("/") && !self.end() {
                    self.pos += 1;
                }
                if self.end() {
                    return Err(Diagnostic::parse(line, 0, "Unterminated /.../ block"));
                }
                let end = self.next().start;
                Some(model_list::parse(&self.source.text[start..end], line)?)
            } else {
                None
            };
            items.push(ModelSpec {
                line,
                name,
                description,
                data,
            });
        }
        self.take(";");
        if items.is_empty() {
            return Err(kw.empty_declaration());
        }
        Ok(Statement::Models(items))
    }
    pub(super) fn solve(&mut self) -> Result<Statement> {
        let token = self.next();
        let name = self.name()?.text;
        let mut kind = String::new();
        let mut objective = String::new();
        let mut maximize = false;
        while self.peek().kind == Kind::Name {
            let word = self.peek().text.to_ascii_lowercase();
            let using = matches!(word.as_str(), "using" | "use" | "us");
            if !using && !word.starts_with("min") && !word.starts_with("max") {
                break;
            }
            let key = self.next();
            if if using {
                !kind.is_empty()
            } else {
                !objective.is_empty()
            } {
                return Err(key.error(format!("Solve statement repeats {}", quoted(&key.text))));
            }
            let value = self.name()?.text.to_ascii_lowercase();
            if using {
                if listed("mpec rmpec emp", &value) {
                    return Err(Diagnostic::new(
                        "NotSupportedError",
                        key.line,
                        0,
                        format!(
                            "Models of type {} are not supported. {}",
                            value.to_ascii_uppercase(),
                            if value == "emp" {
                                "Write the first order conditions of every agent as equations and solve them as an MCP"
                            } else {
                                "Write each complementary pair f =g= 0 and x >= 0 with f*x =l= 0 and solve an NLP, or an MCP if nothing is optimized"
                            }
                        ),
                    ));
                }
                if !listed(
                    "lp mip rmip nlp qcp dnlp minlp miqcp mcp cns rminlp rmiqcp",
                    &value,
                ) {
                    return Err(key.error(format!("Unknown problem type '{value}'")));
                }
                kind = value;
            } else {
                maximize = word.starts_with("max");
                objective = value;
            }
        }
        self.take(";");
        if kind.is_empty() {
            return Err(token.error(format!("Solve statement without model type: write 'solve {name} using lp ...' (or nlp, mip, ...)")));
        }
        if matches!(kind.as_str(), "mcp" | "cns") {
            if !objective.is_empty() {
                return Err(token.error(format!(
                    "Solve ... using {} takes no objective variable or direction",
                    kind.to_ascii_uppercase()
                )));
            }
        } else if objective.is_empty() {
            return Err(token.error(
                "Solve statement missing objective variable (minimizing/maximizing <var>)",
            ));
        }
        Ok(Statement::Solve(Solve {
            line: token.line,
            name: name.to_ascii_lowercase(),
            kind,
            objective,
            maximize,
        }))
    }
    pub(super) fn options(&mut self) -> Result<Statement> {
        let line = self.next().line;
        let mut items = Vec::new();
        while !self.at(";") && !self.at(")") && !self.end() && (items.is_empty() || !self.keyword())
        {
            if self.take(",") {
                continue;
            }
            let key = self.name()?.text.to_ascii_lowercase();
            let setting = if self.take("=") {
                let negative = self.take("-");
                let token = self.next();
                if token.kind == Kind::Number {
                    Setting::Number(if negative {
                        format!("-{}", token.text)
                    } else {
                        token.text
                    })
                } else if !negative && token.kind == Kind::Name {
                    let mut value = token.text.to_ascii_lowercase();
                    if self.peek().line == token.line && self.take(".") {
                        value.push('.');
                        value.push_str(&self.name()?.text.to_ascii_lowercase());
                    }
                    Setting::Text(value)
                } else if !negative && token.kind == Kind::Text {
                    Setting::Text(token.text)
                } else {
                    return Err(token.error(format!("Invalid option value: {}", token.describe())));
                }
            } else if self.at(":") {
                let mut format = Vec::new();
                while self.take(":") {
                    let value = self.next();
                    if value.kind != Kind::Number {
                        return Err(value.expected("a number"));
                    }
                    format.push(
                        value
                            .text
                            .parse::<f64>()
                            .map_err(|_| value.expected("a number"))?
                            as u32,
                    );
                }
                Setting::Format(format)
            } else if self.at("<") || self.at(">") || self.at("<=") || self.at(">=") {
                Setting::Project {
                    op: self.next().text,
                    source: self.name()?.text.to_ascii_lowercase(),
                }
            } else if self.take("(") {
                let mut groups = Vec::new();
                loop {
                    let mut names = Vec::new();
                    loop {
                        names.push(if self.take("*") {
                            "*".into()
                        } else {
                            self.name()?.text.to_ascii_lowercase()
                        });
                        if !self.take(":") {
                            break;
                        }
                    }
                    groups.push(names);
                    if !self.take(",") {
                        break;
                    }
                }
                self.expect(")")?;
                Setting::Match(groups)
            } else {
                Setting::Flag
            };
            items.push((key, setting));
        }
        self.take(";");
        Ok(Statement::Options(line, items))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, parser, source};
    #[test]
    fn solve_in_either_order() {
        let src = source::preprocess(&Job {
            source: "solve m max z using lp; solve m use mip maximizing z;".into(),
            ..Job::default()
        })
        .unwrap();
        let p = parser::parse(&src).unwrap();
        for stmt in &p.statements {
            assert!(matches!(stmt,Statement::Solve(s) if s.maximize&&s.objective=="z"));
        }
    }
}
