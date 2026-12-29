//! Check visibility and data availability in textual order. Declarations are
//! installed before execution, so runtime lookups alone cannot enforce this.
use crate::ast::*;
use crate::error::{Diagnostic, Result};
use crate::source::Source;
use std::collections::{HashMap, HashSet};

struct Symbol {
    kind: SymbolKind,
    comma: bool,
    has_records: bool,
}

pub fn check(program: &Program, source: &Source) -> Result<()> {
    let mut c = Checker {
        program,
        source,
        symbols: HashMap::new(),
        given: HashSet::new(),
    };
    c.body(&program.statements)
}

struct Checker<'a> {
    program: &'a Program,
    source: &'a Source,
    symbols: HashMap<String, Symbol>,
    given: HashSet<String>,
}

impl Checker<'_> {
    fn body(&mut self, statements: &[Statement]) -> Result<()> {
        for stmt in statements {
            match stmt {
                Statement::Alias(_, groups) => {
                    for names in groups {
                        for name in names {
                            if !self.symbols.contains_key(name) {
                                self.symbols.insert(
                                    name.clone(),
                                    Symbol {
                                        kind: SymbolKind::Set,
                                        comma: false,
                                        has_records: false,
                                    },
                                );
                                self.given.insert(name.clone());
                            }
                        }
                    }
                }
                Statement::Declare(items) => {
                    for (n, item) in items.iter().enumerate() {
                        for &k in &item.implicit {
                            let name = &item.domain[k];
                            self.symbols.entry(name.clone()).or_insert(Symbol {
                                kind: SymbolKind::Set,
                                comma: false,
                                has_records: false,
                            });
                            if item.data.is_some() {
                                self.given.insert(name.clone());
                            }
                        }
                        let name = &item.name;
                        let comma = !item.description.is_empty()
                            && item.data.is_none()
                            && items.get(n + 1).is_some_and(|x| x.data.is_some());
                        let symbol = self.symbols.entry(name.clone()).or_insert(Symbol {
                            kind: item.kind,
                            comma,
                            has_records: false,
                        });
                        if symbol.kind != item.kind {
                            return Err(Diagnostic::gap(
                                item.line,
                                format!("conflicting declarations of '{name}'"),
                            ));
                        }
                        if let Some(data) = &item.data {
                            if !data.is_empty() {
                                if symbol.has_records
                                    && !self.source.modes(item.line).enabled("multi")
                                {
                                    return Err(Diagnostic::eval(
                                        item.line,
                                        format!(
                                            "'{name}' already got its data in an earlier statement, and a second one would replace them. Remove one of them, or write $onMulti before this line to merge both ($onMultiR to replace the first)"
                                        ),
                                    ));
                                }
                                symbol.has_records = true;
                            }
                            self.given.insert(name.clone());
                        }
                    }
                }
                Statement::Assign {
                    target,
                    condition,
                    value,
                } => {
                    self.visible(&target.name, target.line)?;
                    for &arg in &target.args {
                        self.expression(arg)?;
                    }
                    if let Some(id) = condition {
                        self.expression(*id)?;
                    }
                    self.expression(*value)?;
                    self.given.insert(target.name.clone());
                }
                Statement::Display {
                    condition, items, ..
                } => {
                    if let Some(id) = condition {
                        self.expression(*id)?;
                    }
                    for &id in items {
                        self.expression(id)?;
                    }
                }
            }
        }
        Ok(())
    }
    fn visible(&self, name: &str, line: usize) -> Result<()> {
        if self.program.names.contains_key(name) && !self.symbols.contains_key(name) {
            return Err(Diagnostic::eval(
                line,
                format!("Undeclared symbol '{name}' (GAMS error 140). Declare it before this line"),
            ));
        }
        Ok(())
    }
    fn need(&mut self, r: &Reference) -> Result<()> {
        let name = &r.name;
        self.visible(name, r.line)?;
        let Some(sym) = self.symbols.get(name) else {
            return Ok(());
        };
        if self.given.contains(name) {
            return Ok(());
        }
        if matches!(sym.kind, SymbolKind::Var | SymbolKind::Eq)
            && matches!(
                r.attr.as_str(),
                "l" | "m" | "infeas" | "slack" | "slacklo" | "slackup"
            )
            && !self.source.modes(r.line).enabled("implicitassign")
        {
            let kind = if sym.kind == SymbolKind::Var {
                "variable"
            } else {
                "equation"
            };
            return Err(Diagnostic::eval(
                r.line,
                format!(
                    "{name}.{} is used, but {kind} '{name}' has no values yet (GAMS error 141): no assignment and no solve of a model with it stands before this line",
                    r.attr
                ),
            ));
        }
        if !r.attr.is_empty() {
            return Ok(());
        }
        if self.source.modes(r.line).enabled("implicitassign") {
            self.given.insert(name.clone());
            return Ok(());
        }
        let (kind, what, give) = match sym.kind {
            SymbolKind::Param => ("Parameter", "values", "a value"),
            SymbolKind::Set => ("Set", "elements", "elements"),
            _ => return Ok(()),
        };
        let advice = if sym.comma {
            "; a comma in a text without quotes also ends the declaration of a symbol before its data"
        } else {
            ""
        };
        Err(Diagnostic::eval(
            r.line,
            format!(
                "{kind} '{name}' is declared, but has no {what} at this point (GAMS error 141). Give it {give} in its declaration, or assign or load it before this line{advice}"
            ),
        ))
    }
    fn expression(&mut self, id: Id) -> Result<()> {
        let mut todo = vec![id];
        while let Some(id) = todo.pop() {
            match &self.program.exprs[id].expr {
                Expr::Ref(r) => {
                    self.need(r)?;
                    for &arg in &r.args {
                        if let Expr::Ref(x) = &self.program.exprs[arg].expr
                            && x.args.is_empty()
                        {
                            self.visible(&x.name, x.line)?;
                        } else {
                            todo.push(arg);
                        }
                    }
                }
                Expr::Binary(_, a, b) => {
                    todo.push(*b);
                    todo.push(*a);
                }
                Expr::Neg(x) | Expr::Not(x) => todo.push(*x),
                Expr::Tuple(ids) => todo.extend(ids.iter().rev()),
                Expr::Call(name, args) => {
                    for &id in args.iter().rev() {
                        if matches!(
                            name.as_str(),
                            "ord" | "card" | "sameas" | "diag" | "readycollect"
                        ) && let Expr::Ref(r) = &self.program.exprs[id].expr
                            && r.args.is_empty()
                        {
                            self.visible(&r.name, r.line)?;
                        } else {
                            todo.push(id);
                        }
                    }
                }
                _ => {}
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    #[test]
    fn rejects_late_declarations_and_data() {
        for (src, code) in [
            ("scalar r; r=q; scalar q /2/;", "140"),
            ("scalar q,r; r=q; scalar q /2/;", "141"),
        ] {
            let result = run(&Job {
                source: src.into(),
                ..Job::default()
            });
            assert!(result["error"]["message"].as_str().unwrap().contains(code));
        }
    }
}
