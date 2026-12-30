//! External jobs belong to the host session for this program. Even when
//! replay supplies process numbers, only a handle actually returned by
//! this session may be polled or stopped.
use super::{Diagnostic, Result, Runtime, command_reply, json};
use std::collections::BTreeMap;

#[derive(Default)]
pub(crate) struct Jobs {
    last: u32,
    handles: BTreeMap<u32, u32>,
}
impl Jobs {
    pub(crate) fn last(&self) -> u32 {
        self.last
    }
}

impl Runtime<'_> {
    pub(super) fn start_command(&mut self, line: usize, command: &str) -> Result<()> {
        let request = json!({"start":command,"compile":false,"env":self.env});
        let reply = command_reply(self.options, line, &request, &|why| {
            Diagnostic::eval(line, why)
        })?;
        let handle = reply["pid"]
            .as_u64()
            .and_then(|n| u32::try_from(n).ok())
            .filter(|&n| n > 0)
            .ok_or_else(|| Diagnostic::gap(line, "invalid host job handle"))?;
        let id = if self.options.system_inputs.is_some() {
            let number = self.system_read("jobpid", line)?;
            if number <= 0. || number > u32::MAX as f64 || number.fract() != 0. {
                return Err(Diagnostic::gap(line, "invalid jobpid during replay"));
            }
            number as u32
        } else {
            handle
        };
        self.jobs.handles.insert(id, handle);
        self.jobs.last = id;
        Ok(())
    }

    pub(crate) fn command_job(&self, action: &str, number: f64, line: usize) -> Result<f64> {
        let status = action == "jobstatus";
        if !number.is_finite() || number <= 0. {
            return Ok(0.);
        }
        let id = number.trunc();
        let Some(handle) = (id <= f64::from(u32::MAX))
            .then(|| self.jobs.handles.get(&(id as u32)))
            .flatten()
        else {
            return Ok(if status { 3. } else { 0. });
        };
        let request = json!({"job":action,"pid":handle,"compile":false});
        let reply = command_reply(self.options, line, &request, &|why| {
            Diagnostic::eval(line, why)
        })?;
        if let Some(code) = reply["code"].as_i64().and_then(|n| i32::try_from(n).ok()) {
            self.errorlevel.set(code);
            Ok(if status { 2. } else { 0. })
        } else if reply["running"] == true {
            // The job was running when the host received this request.
            // A stop request returns one only in this state.
            Ok(1.)
        } else {
            Err(Diagnostic::gap(line, "invalid host job status"))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, Options, host::Host, run};
    use serde_json::Value;
    use std::{cell::RefCell, rc::Rc};
    #[derive(Debug, Default)]
    struct Worker(RefCell<Vec<Value>>);
    impl Host for Worker {
        fn invoke(
            &self,
            request: &Value,
            _: &dyn Fn(&str, bool) -> Value,
        ) -> std::result::Result<Value, String> {
            self.0.borrow_mut().push(request.clone());
            if request["start"] == "child" {
                return Ok(json!({"pid":42}));
            }
            assert_eq!(request["pid"], 42);
            if self.0.borrow().len() <= 3 {
                Ok(json!({"running":true}))
            } else {
                Ok(json!({"code":-9}))
            }
        }
    }

    #[test]
    fn only_a_registered_handle_can_be_stopped_and_the_exit_code_is_visible() {
        for recorded in [None, Some(12345_u32)] {
            let host = Rc::new(Worker::default());
            let job=Job{
                source:"scalar a,b,c,d,e,f,g,h; a=jobStatus(99999); b=jobKill(99999); execute.async 'child'; h=jobhandle; c=jobstatus(h+0.5);d=jobkill(h);e=jobstatus(h);f=errorlevel;g=jobterminate(h);".into(),
                options:Options{allow_exec:true,host:Some(host.clone()),system_inputs:recorded.map(|id|vec![("jobpid".into(),f64::from(id))]),..Options::default()}
            };
            let out = run(&job);
            let params = &out["state"]["params"];
            for (key, n) in [
                ("a", 3.),
                ("c", 1.),
                ("d", 1.),
                ("e", 2.),
                ("f", -9.),
                ("h", f64::from(recorded.unwrap_or(42))),
            ] {
                assert_eq!(params[key]["records"][0][1], json!(n), "{out}");
            }
            for key in ["b", "g"] {
                assert_eq!(params[key]["records"], json!([]));
            }
            assert_eq!(host.0.borrow().len(), 5);
        }
    }

    #[test]
    fn no_external_program_starts_while_checking_or_without_both_permissions() {
        for (allow_exec, allow_file_io, check_only) in [
            (true, true, true),
            (false, true, false),
            (true, false, false),
        ] {
            let host = Rc::new(Worker::default());
            let job = Job {
                source: "execute.async 'child';".into(),
                options: Options {
                    host: Some(host.clone()),
                    allow_exec,
                    allow_file_io,
                    check_only,
                    ..Default::default()
                },
            };
            let out = run(&job);
            assert_eq!(out.get("error").is_some(), !check_only, "{out}");
            assert!(host.0.borrow().is_empty());
        }
    }
}
