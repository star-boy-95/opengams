//! Functions of the calling program that take part in solves. They are not
//! external code: the GAMS program can neither name nor trigger them, so
//! they do not depend on `allow_exec`.
use crate::arithmetic::read_number;
use crate::ast::Solve;
use crate::error::{Diagnostic, Result};
use crate::generate::Problem;
use crate::results::{Solution, report};
use crate::runtime::Runtime;
use serde_json::{Value, json};
use std::cell::Cell;

#[derive(Clone, Copy, Debug, Default, serde::Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Callbacks {
    /// The caller solves the models.
    pub solve: bool,
    /// The caller receives each finished solve instead of the list of all.
    pub record: bool,
}

/// What the caller already knows. Labels only ever follow the ones before.
#[derive(Default)]
pub(crate) struct Told {
    labels: Cell<usize>,
}

pub(crate) fn solution(reply: &Value, p: &Problem) -> Option<(Solution, f64)> {
    let list = |name: &str, len: usize| -> Option<Vec<f64>> {
        let values = reply[name].as_array()?;
        (values.is_empty() || values.len() == len)
            .then(|| values.iter().map(read_number).collect())?
    };
    let optional = |name: &str| match &reply[name] {
        Value::Null => Some(None),
        x => read_number(x).map(Some),
    };
    let status = |name: &str| u8::try_from(reply[name].as_u64()?).ok();
    let (n, m) = (p.cols.len(), p.rows.len());
    Some((
        Solution {
            solver: reply["solver"].as_str()?.into(),
            message: reply["message"].as_str()?.into(),
            asked: reply["asked"].as_u64(),
            model_status: status("model_status")?,
            solve_status: status("solve_status")?,
            objective: optional("objective")?,
            bound: optional("best_bound")?,
            gap: optional("mip_gap")?,
            primal: list("primal", n)?,
            reduced: list("reduced_costs", n)?,
            levels: list("equation_levels", m)?,
            duals: list("duals", m)?,
            iterations: i32::try_from(reply["iterations"].as_i64()?).ok()?,
            nodes: reply["nodes"].as_i64()?,
            ..Default::default()
        },
        read_number(&reply["solve_time"])?,
    ))
}

impl Runtime<'_> {
    fn call(&self, line: usize, request: &mut Value) -> Result<Value> {
        let caller = self
            .options
            .caller
            .as_ref()
            .ok_or_else(|| Diagnostic::gap(line, "a callback requires a caller"))?;
        // A second run would call the function again.
        self.options.undo.finish();
        let labels = self.labels.visible();
        let known = self.told.labels.replace(labels.len());
        if known == 0 {
            request["names"] = json!(self.program.names);
        }
        request["labels"] = json!(labels[known.min(labels.len())..]);
        let reply = caller
            .invoke(request, &|_, _| {
                json!({"state":self.snapshot(),"initial_params":self.initial_params,
                    "source":self.source.text,"values_read":self.source.values_read,"solves":self.solves})
            })
            .map_err(|why| Diagnostic::gap(line, why))?;
        if let Some(message) = reply["error"].as_str() {
            return Err(Diagnostic::eval(line, message));
        }
        Ok(reply)
    }

    /// The caller's solution of a generated model and its solve time.
    pub(crate) fn ask_solution(
        &self,
        s: &Solve,
        p: &Problem,
        solver: Option<&str>,
    ) -> Result<(Solution, f64)> {
        let item = self.question(s, p);
        let reply = self.call(s.line, &mut json!({"solve":item,"solver":solver}))?;
        solution(&reply, p)
            .ok_or_else(|| Diagnostic::gap(s.line, "invalid solution of the callback"))
    }

    fn question(&self, s: &Solve, p: &Problem) -> Value {
        let mut item = Solution::default().record(s, p, &self.labels);
        item["problem"] = report::problem(self, s, p);
        item
    }

    /// Let the caller solve a model while the program goes on. At most
    /// `limit` of these solves may run at the same time.
    pub(crate) fn ask_background(
        &self,
        s: &Solve,
        p: &Problem,
        solver: Option<&str>,
        id: u64,
        limit: usize,
    ) -> Result<()> {
        let item = self.question(s, p);
        let mut request = json!({"solve":item,"solver":solver,"background":id,"limit":limit});
        self.call(s.line, &mut request).map(|_| ())
    }

    pub(crate) fn tell_solve(&self, line: usize, record: Value) -> Result<()> {
        self.call(line, &mut json!({"solved":record})).map(|_| ())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, Options, Output, host::Host, run};
    use std::{cell::RefCell, rc::Rc};

    #[derive(Debug, Default)]
    struct Caller {
        seen: RefCell<Vec<Value>>,
        fail: bool,
    }
    impl Host for Caller {
        fn invoke(
            &self,
            request: &Value,
            lookup: &dyn Fn(&str, bool) -> Value,
        ) -> std::result::Result<Value, String> {
            let mut seen = request.clone();
            seen["level"] = lookup("*", true)["state"]["vars"]["x"]["level"].clone();
            self.seen.borrow_mut().push(seen);
            if self.fail {
                return Ok(json!({"error":"stop"}));
            }
            Ok(
                json!({"solver":"mine","message":"","model_status":1,"solve_status":1,
                "objective":7.,"primal":[7.,7.],"reduced_costs":[],"equation_levels":[0.],"duals":["EPS"],
                "iterations":2,"nodes":0,"solve_time":0.5}),
            )
        }
    }
    const MODEL: &str =
        "set i /a/; variables x, z; equation e; e.. z =e= x; model m /all/; option lp=cplex;
        solve m using lp min z; scalar t; t = m.resusd; x.up = 1; solve m using lp max z;";

    fn job(callbacks: Callbacks, caller: &Rc<Caller>) -> Value {
        run(&Job {
            source: MODEL.into(),
            options: Options {
                output: Output::Detailed,
                callbacks,
                caller: Some(caller.clone()),
                ..Default::default()
            },
        })
    }

    #[test]
    fn the_caller_solves_and_receives_the_records() {
        let caller = Rc::new(Caller::default());
        let both = Callbacks {
            solve: true,
            record: true,
        };
        let out = job(both, &caller);
        assert_eq!(out["solves"], json!([]), "{out}");
        assert_eq!(out["state"]["vars"]["x"]["level"], json!([[[], 7.]]));
        assert_eq!(out["state"]["params"]["t"]["records"], json!([[[], 0.5]]));
        let seen = caller.seen.borrow();
        let [first, told, second, _] = seen.as_slice() else {
            panic!("{seen:?}")
        };
        assert_eq!(
            (&first["solver"], &first["labels"]),
            (&json!("cplex"), &json!(["a"]))
        );
        assert_eq!(first["names"]["x"], "x");
        assert_eq!(told["solved"]["primal"], json!([7., 7.]));
        assert_eq!(told["solved"]["problem"], first["solve"]["problem"]);
        // A finished solve is announced before its levels are stored.
        assert_eq!((&told["level"], &told["labels"]), (&json!([]), &json!([])));
        assert_eq!(second["level"], json!([[[], 7.]]));
    }

    #[test]
    fn a_failing_function_ends_the_program_with_its_state() {
        let caller = Rc::new(Caller {
            fail: true,
            ..Default::default()
        });
        let solve = Callbacks {
            solve: true,
            ..Default::default()
        };
        let out = job(solve, &caller);
        assert_eq!(out["error"]["message"], "stop", "{out}");
        assert_eq!(caller.seen.borrow().len(), 1);
    }
}
