//! The handle functions are evaluated in ordinary expression order.
//! readyCollect takes a whole parameter, without an implicit domain loop.
use crate::ast::{Expr, Id, Reference};
use crate::error::{Diagnostic, Result};
use crate::runtime::{Env, Runtime};

pub(crate) fn function(name: &str) -> bool {
    matches!(
        name,
        "handlestatus"
            | "handlecollect"
            | "handlesubmit"
            | "handledelete"
            | "readycollect"
            | "jobstatus"
            | "jobkill"
            | "jobterminate"
            | "sleep"
    )
}

pub(super) fn valid(n: f64) -> bool {
    n > 0. && n.is_finite() && n.fract() == 0.
}

pub(super) use crate::arithmetic::general as g;

fn signature(name: &str, arity: usize, line: usize) -> Diagnostic {
    if name == "readycollect" {
        Diagnostic::eval(
            line,
            "readyCollect(handles, maxWait) needs a parameter without indices or model.handle",
        )
    } else {
        Diagnostic::eval(line, format!("{name}() expects 1 argument(s), got {arity}"))
    }
}

/// readyCollect reads all handles of a parameter, or that of a model.
pub(crate) fn ready_operand<'r>(
    rt: &'r Runtime<'_>,
    args: &[Id],
    line: usize,
) -> Result<&'r Reference> {
    if let [first] | [first, _] = args
        && let Expr::Ref(r) = &rt.program.exprs[*first].expr
        && r.args.is_empty()
        && (r.attr.is_empty() && rt.params.contains_key(&r.name)
            || r.attr == "handle" && rt.models.list.contains_key(&r.name))
    {
        return Ok(r);
    }
    Err(signature("readycollect", args.len(), line))
}

pub(crate) fn in_equation(name: &str, arity: usize, line: usize) -> Diagnostic {
    if arity != 1 && !(name == "readycollect" && arity == 2) {
        return signature(name, arity, line);
    }
    let name = if name == "readycollect" {
        "readyCollect"
    } else {
        name
    };
    Diagnostic::eval(line, format!("{name}() cannot be used in an equation"))
}

impl Runtime<'_> {
    fn ready_collect(&self, args: &[Id], line: usize, env: &Env) -> Result<f64> {
        let r = ready_operand(self, args, line)?;
        let mut handles = Vec::new();
        if let Some(p) = self.params.get(&r.name) {
            handles.extend(p.values.values().copied());
        } else {
            let handle = self.model_value(r)?;
            if handle != 0. {
                handles.push(handle);
            }
        }
        let wait = match args {
            [_, seconds] => self.eval(*seconds, env)?,
            _ => f64::INFINITY,
        };
        self.grid.borrow_mut().ready(self, &handles, wait, line)
    }

    pub(crate) fn grid_call(&self, name: &str, args: &[Id], line: usize, env: &Env) -> Result<f64> {
        if name == "readycollect" {
            return self.ready_collect(args, line, env);
        }
        let [arg] = args else {
            return Err(signature(name, args.len(), line));
        };
        let n = self.eval(*arg, env)?;
        if matches!(name, "jobstatus" | "jobkill" | "jobterminate") {
            return self.command_job(name, n, line);
        }
        if name == "sleep" {
            if !(0. ..1e6).contains(&n) {
                return Err(Diagnostic::eval(
                    line,
                    format!("sleep() cannot wait {} seconds", g(n)),
                ));
            }
            if cfg!(target_family = "wasm") {
                return Err(Diagnostic::gap(line, "sleep() needs a blocking host"));
            }
            std::thread::sleep(std::time::Duration::from_secs_f64(n));
            return Ok(n);
        }
        let mut grid = self.grid.borrow_mut();
        grid.poll()?;
        let errors = grid.messages.len();
        let id = if valid(n) { n as u64 } else { 0 };
        if name != "handledelete" {
            grid.observe(self, id, line)?;
        }
        let result = match name {
            "handlestatus" => grid.jobs.get(&id).map_or(0., |j| j.status().into()),
            "handlecollect" => {
                let r = grid.collect(id)?;
                if !grid.pending.is_empty() {
                    self.has_pending_grid.set(true);
                }
                r
            }
            "handledelete" => grid.delete(n)?,
            "handlesubmit" => grid.resubmit(n)?,
            _ => return Err(Diagnostic::gap(line, "unknown handle operation")),
        };
        if grid.messages.len() != errors {
            self.system.count_error();
        }
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_positive_whole_handles_are_valid() {
        for n in [-1., 0., 0.5, f64::INFINITY, f64::NAN] {
            assert!(!valid(n));
        }
        assert!(valid(1.));
        assert_eq!(g(12345678.), "1.23457e+07");
        assert_eq!(g(-0.5), "-0.5");
        assert_eq!(g(f64::NAN), "nan");
    }
}
