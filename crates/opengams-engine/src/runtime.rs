//! Compile declarations once and execute statements against the same store.
use crate::Options;
use crate::arithmetic::{self, Op, flag, number, truth};
use crate::ast::*;
use crate::error::{Diagnostic, Result, quoted};
use crate::source::Source;
use crate::store::{Parameter, records};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap};

pub type Env = HashMap<String, Key>;

pub struct Runtime<'a> {
    pub program: &'a Program,
    pub source: &'a Source,
    pub options: &'a Options,
    pub params: BTreeMap<String, Parameter>,
    pub displays: Vec<Value>,
    pub log: Vec<String>,
    pub solves: Vec<Value>,
    pub before: Option<Value>,
}

impl<'a> Runtime<'a> {
    pub fn new(program: &'a Program, source: &'a Source, options: &'a Options) -> Self {
        Self {
            program,
            source,
            options,
            params: BTreeMap::new(),
            displays: Vec::new(),
            log: Vec::new(),
            solves: Vec::new(),
            before: None,
        }
    }

    pub fn snapshot(&self) -> Value {
        let p = self.program;
        let params: BTreeMap<_, _> = self
            .params
            .iter()
            .map(|(name, s)| (name, s.snapshot(&p.labels)))
            .collect();
        json!({"title":self.source.title,"labels":p.labels.spelling,"names":p.names,"aliases":{},"acronyms":[],
            "sets":{},"params":params,"vars":{},"eqs":{},"models":{},"displays":self.displays,"log":self.log})
    }

    pub fn run(&mut self) -> Result<()> {
        if self.options.allow_exec {
            return Err(Diagnostic::gap(1, "external execution needs a host"));
        }
        if self
            .options
            .param_overrides
            .as_ref()
            .is_some_and(|v| v.as_object().is_none_or(|m| !m.is_empty()))
        {
            return Err(Diagnostic::gap(1, "parameter overrides"));
        }
        let mut env = Env::new();
        for stmt in &self.program.statements {
            if let Statement::Declare(items) = stmt {
                for item in items {
                    self.declare(item)?;
                }
            }
        }
        for stmt in &self.program.statements {
            self.execute(stmt, &mut env)?;
        }
        Ok(())
    }

    fn declare(&mut self, item: &Declaration) -> Result<()> {
        if item.kind != SymbolKind::Param || !item.domain.is_empty() || !item.implicit.is_empty() {
            return Err(Diagnostic::gap(
                item.line,
                "indexed or non-parameter declaration",
            ));
        }
        let p = self.params.entry(item.name.clone()).or_default();
        let modes = self.source.modes(item.line);
        if p.data && item.data.is_some() && !modes.enabled("multi") {
            return Err(repeated_data(&item.name, item.line));
        }
        if p.description.is_empty() {
            p.description.clone_from(&item.description);
        }
        p.scalar |= item.subtype == "scalar";
        if let Some(data) = &item.data {
            p.data = true;
            p.given = true;
            if modes.enabled("multir") {
                p.values.clear();
            }
            for record in data {
                p.set(record.key.clone(), record.value);
            }
        }
        Ok(())
    }
    fn execute(&mut self, stmt: &Statement, env: &mut Env) -> Result<()> {
        match stmt {
            Statement::Declare(_) => {}
            Statement::Assign {
                target,
                condition,
                value,
            } => self.assign(target, *condition, *value, env)?,
            Statement::Display {
                line,
                condition,
                items,
            } => {
                if self.test(*condition, env)? {
                    for (n, &id) in items.iter().enumerate() {
                        self.displays.push(self.display(*line, id, env, n > 0)?);
                    }
                }
            }
        }
        Ok(())
    }
    fn assign(
        &mut self,
        target: &Reference,
        cond: Option<Id>,
        value: Id,
        env: &mut Env,
    ) -> Result<()> {
        let name = &target.name;
        if !self.params.contains_key(name) {
            return Err(Diagnostic::eval(
                target.line,
                format!("Cannot assign to undeclared symbol {}", quoted(name)),
            ));
        }
        if !target.attr.is_empty() || !target.args.is_empty() {
            return Err(Diagnostic::gap(
                target.line,
                "indexed assignment or attribute",
            ));
        }
        let rhs = if self.test(cond, env)? {
            Some(self.eval(value, env)?)
        } else {
            None
        };
        if let Some(p) = self.params.get_mut(name) {
            if let Some(x) = rhs {
                p.set(Vec::new(), x);
            }
            p.given = true;
        }
        Ok(())
    }

    fn parameter(&self, r: &Reference) -> Result<&Parameter> {
        let name = &r.name;
        let Some(p) = self.params.get(name) else {
            return Err(Diagnostic::eval(
                r.line,
                format!("Undeclared symbol {}", quoted(name)),
            ));
        };
        if !p.given && !self.source.modes(r.line).enabled("implicitassign") {
            return Err(Diagnostic::eval(
                r.line,
                format!(
                    "Parameter '{}' is declared, but has no values at this point (GAMS error 141). Give it a value in its declaration, or assign or load it before this line",
                    name
                ),
            ));
        }
        Ok(p)
    }

    fn read(&self, r: &Reference, _env: &Env) -> Result<f64> {
        if !r.attr.is_empty() || !r.args.is_empty() {
            return Err(Diagnostic::gap(r.line, "attribute or indexed read"));
        }
        Ok(self.parameter(r)?.get(&[]))
    }
    fn test(&self, id: Option<Id>, env: &Env) -> Result<bool> {
        id.map_or(Ok(true), |x| self.eval(x, env).map(truth))
    }
    pub fn eval(&self, id: Id, env: &Env) -> Result<f64> {
        let node = &self.program.exprs[id];
        let line = node.line;
        match &node.expr {
            Expr::Number(x) => Ok(*x),
            Expr::Neg(x) => Ok(arithmetic::neg(self.eval(*x, env)?)),
            Expr::Not(x) => Ok(flag(!truth(self.eval(*x, env)?))),
            Expr::Binary(Op::When, x, cond) => {
                if truth(self.eval(*cond, env)?) {
                    self.eval(*x, env)
                } else {
                    Ok(0.0)
                }
            }
            Expr::Binary(op, a, b) => {
                arithmetic::binary(*op, self.eval(*a, env)?, self.eval(*b, env)?, line)
            }
            Expr::Call(name, args) => self.function(name, args, env, line),
            Expr::Ref(r) => self.read(r, env),
            Expr::Tuple(_) | Expr::Text(_) => Err(Diagnostic::gap(line, "non-numeric expression")),
        }
    }
    fn function(&self, name: &str, args: &[Id], env: &Env, line: usize) -> Result<f64> {
        match (name, args) {
            ("ifthen", [c, t, f]) => {
                return self.eval(if truth(self.eval(*c, env)?) { *t } else { *f }, env);
            }
            (
                "timecomp" | "timestart" | "timeclose" | "execerror" | "errorlevel" | "jobhandle",
                [],
            ) => return Ok(0.0),
            ("execseed", []) => return Ok(3141.0),
            ("gamsrelease", []) => return Ok(55.2),
            ("gamsversion", []) => return Ok(552.0),
            ("sum" | "prod" | "smin" | "smax" | "ord" | "card" | "sameas" | "diag", _) => {
                return Err(Diagnostic::gap(line, format!("{name}()")));
            }
            _ => {}
        }
        let values = args
            .iter()
            .map(|&id| self.eval(id, env))
            .collect::<Result<Vec<_>>>()?;
        arithmetic::call(name, &values, line)
    }
    fn display(&self, line: usize, id: Id, env: &Env, follows: bool) -> Result<Value> {
        let mut kind = "";
        let mut label = "expr".to_owned();
        let mut text = "";
        let mut dim = 0;
        let data = match &self.program.exprs[id].expr {
            Expr::Text(s) => {
                label.clear();
                json!(s)
            }
            Expr::Ref(r) if r.args.is_empty() => {
                let p = self.parameter(r)?;
                label.clone_from(&r.name);
                if !r.attr.is_empty() {
                    label.push('.');
                    label.push_str(&r.attr);
                }
                kind = "PARAMETER";
                text = &p.description;
                dim = p.domain.len();
                if dim == 0 {
                    number(p.get(&[]))
                } else {
                    json!(records(&self.program.labels, &p.values))
                }
            }
            _ => number(self.eval(id, env)?),
        };
        Ok(
            json!({"line":line,"label":label,"kind":kind,"dim":dim,"text":text,"data":data,
            "default":0.0,"decimals":3,"layout":[],"width":10,"follows":follows}),
        )
    }
}

fn repeated_data(name: &str, line: usize) -> Diagnostic {
    Diagnostic::eval(
        line,
        format!(
            "'{name}' already got its data in an earlier statement, and a second one would replace them. Remove one of them, or write $onMulti before this line to merge both ($onMultiR to replace the first)"
        ),
    )
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};
    fn sample(source: &str) -> Value {
        run(&Job {
            source: source.into(),
            ..Job::default()
        })
    }
    #[test]
    fn through_display() {
        let v = sample("Scalar X price /3/,b; b=-2**2+X; display 'result',b; b=0;");
        assert_eq!(v["state"]["params"]["b"]["records"], json!([]));
        assert_eq!(v["state"]["displays"][1]["data"], -1.0);
        assert_eq!(v["state"]["names"]["x"], "X");
    }
    #[test]
    fn lazy_dollar_and_ifthen() {
        let v = sample("scalar a; a=ifthen(0,1/0,3)+(1/0)$0; display a;");
        assert_eq!(v["state"]["displays"][0]["data"], 3.0);
        let v = sample("scalar a /2/; display a;\na=1/eps;");
        assert_eq!(v["error"]["line"], 2);
        assert_eq!(v["displays"][0]["data"], 2.0);
    }
}
