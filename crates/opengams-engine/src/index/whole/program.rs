//! Check every statement and equation before the first one runs, as GAMS
//! does when it compiles. The same mistakes are found when a statement runs
//! or a model is solved, but a branch may never run, and an equation may
//! belong to no model.
use super::*;
use crate::ast::{Control, Loop, Statement};

impl Runtime<'_> {
    pub(crate) fn check_program(&self) -> Result<()> {
        let variables = |name: &str| self.vars.contains_key(name);
        let mut check = Whole {
            early: true,
            ..self.whole_check(&Env::new(), false)
        };
        check.body(
            &self.program.statements,
            &self.program.exprs.varying(variables),
        )
    }
}

/// Only mistakes of the program count. What the engine does not support is
/// no reason to refuse a statement that may never run.
fn mistake(result: Result<()>) -> Result<()> {
    match result {
        Err(why) if why.kind == "EvaluationError" => Err(why),
        _ => Ok(()),
    }
}

impl Whole<'_> {
    fn values<'i>(&mut self, ids: impl IntoIterator<Item = &'i Id>) -> Result<()> {
        ids.into_iter().try_for_each(|&id| mistake(self.value(id)))
    }

    /// Check with the indices of the enclosing loops, and keep only those.
    fn scoped(&mut self, check: impl FnOnce(&mut Self) -> Result<()>) -> Result<()> {
        let outer = self.scope.clone();
        let result = check(self);
        self.scope = outer;
        result
    }

    fn body(&mut self, statements: &[Statement], varying: &[bool]) -> Result<()> {
        for statement in statements {
            match statement {
                Statement::Assign {
                    target,
                    condition,
                    value,
                } => self.scoped(|check| {
                    mistake(check.head(target, *condition))?;
                    mistake(check.value(*value))
                })?,
                Statement::Define(eq) => {
                    self.equation = true;
                    self.scoped(|check| {
                        mistake(check.head(&eq.head, eq.condition))?;
                        mistake(check.term(eq.left, varying))?;
                        mistake(check.term(eq.right, varying))
                    })?;
                    self.equation = false;
                }
                Statement::Display { condition, .. } => self.values(condition)?,
                Statement::Exchange(e) => self.values(&e.condition)?,
                Statement::Put(put) => self.values(&put.conditions)?,
                Statement::Control(line, control) => self.control_flow(*line, control, varying)?,
                _ => {}
            }
        }
        Ok(())
    }

    fn control_flow(&mut self, line: usize, control: &Control, varying: &[bool]) -> Result<()> {
        match control {
            Control::If {
                branches,
                otherwise,
            } => {
                for (condition, body) in branches {
                    self.values([condition])?;
                    self.body(body, varying)?;
                }
                self.body(otherwise, varying)
            }
            Control::Jump { conditions, .. } | Control::Abort { conditions, .. } => {
                self.values(conditions)
            }
            Control::Iterate(Loop::Domain(domain), body) => self.scoped(|check| {
                mistake(check.loop_domain(*domain, line))?;
                check.body(body, varying)
            }),
            Control::Iterate(kind, body) => {
                match kind {
                    Loop::For {
                        start, end, step, ..
                    } => {
                        self.values([start, end])?;
                        self.values(step)?;
                    }
                    Loop::While(condition) | Loop::Repeat(condition) => {
                        self.values([condition])?;
                    }
                    Loop::Domain(_) => {}
                }
                self.body(body, varying)
            }
        }
    }

    fn loop_domain(&mut self, domain: Id, line: usize) -> Result<()> {
        let plan = Domain::build(self.rt, &[domain], &self.scope, true, line)?;
        for condition in self.control(&plan)? {
            self.value(condition)?;
        }
        Ok(())
    }
}
