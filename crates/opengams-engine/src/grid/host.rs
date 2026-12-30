//! Solves in the background by a function of the caller. The host runs them
//! in its own threads. The program asks it which of them have ended.
use super::{Answer, Task};
use crate::callback;
use crate::error::{Diagnostic, Result};
use crate::host::Host;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::rc::Rc;

pub(super) struct Remote {
    caller: Rc<dyn Host>,
    tasks: BTreeMap<u64, Task>,
}

impl Remote {
    pub fn new(caller: Rc<dyn Host>) -> Self {
        Self {
            caller,
            tasks: BTreeMap::new(),
        }
    }

    pub fn started(&mut self, id: u64, task: Task) {
        self.tasks.insert(id, task);
    }

    fn invoke(&self, request: Value) -> Result<Value> {
        // Nothing here lets a function of the caller look at the program.
        self.caller
            .invoke(&request, &|_, _| Value::Null)
            .map_err(|why| Diagnostic::gap(0, why))
    }

    pub fn again(&mut self, id: u64, task: Task) -> Result<()> {
        self.invoke(json!({"again":id}))?;
        self.started(id, task);
        Ok(())
    }

    /// The host need not start it any more.
    pub fn forget(&mut self, id: u64) -> Result<()> {
        if self.tasks.remove(&id).is_some() {
            self.invoke(json!({"forget":id}))?;
        }
        Ok(())
    }

    /// The solves that have ended since the last call. Without any, wait for
    /// one up to this time. None ends the solves that run and skips the rest.
    pub fn answers(&mut self, seconds: Option<f64>) -> Result<Vec<(u64, Answer)>> {
        if self.tasks.is_empty() {
            return Ok(Vec::new());
        }
        let reply = self.invoke(json!({"answers":seconds}))?;
        let invalid = || Diagnostic::gap(0, "invalid answer of a solve in the background");
        let mut out = Vec::new();
        for item in reply["answers"].as_array().ok_or_else(invalid)? {
            let id = item[0].as_u64().ok_or_else(invalid)?;
            let Some(task) = self.tasks.remove(&id) else {
                continue;
            };
            let (result, solved) = if let Some(message) = item[1]["error"].as_str() {
                (Err(Diagnostic::eval(task.s.line, message)), 0.)
            } else {
                let (solution, time) = callback::solution(&item[1], &task.p).ok_or_else(invalid)?;
                (Ok(solution), time)
            };
            let answer = Answer {
                task,
                result,
                solved,
            };
            out.push((id, answer));
        }
        Ok(out)
    }
}
