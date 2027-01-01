//! Nondeterministic host observations can be supplied in recorded order by
//! a replay. Live jobs sample their own clocks and physical process usage.
use super::Runtime;
use crate::error::{Diagnostic, Result};
use std::cell::Cell;

pub(crate) struct System {
    #[cfg(any(not(target_family = "wasm"), target_os = "wasi"))]
    start: std::time::Instant,
    #[cfg(feature = "native")]
    cpu: Option<f64>,
    #[cfg(all(
        feature = "native",
        any(not(target_family = "wasm"), target_os = "wasi")
    ))]
    began: Cell<Option<f64>>,
    next: Cell<usize>,
    errors: Cell<i64>,
    pub(super) seed: i64,
    pub(super) random: std::cell::RefCell<crate::random::Generator>,
}

impl Default for System {
    fn default() -> Self {
        Self {
            #[cfg(any(not(target_family = "wasm"), target_os = "wasi"))]
            start: std::time::Instant::now(),
            #[cfg(feature = "native")]
            cpu: opengams_native::clock::cpu_seconds(),
            #[cfg(all(
                feature = "native",
                any(not(target_family = "wasm"), target_os = "wasi")
            ))]
            began: Cell::new(None),
            next: Cell::new(0),
            errors: Cell::new(0),
            seed: 3141,
            random: std::cell::RefCell::new(crate::random::Generator::new(3141)),
        }
    }
}

#[derive(Debug, Default, serde::Serialize, serde::Deserialize)]
pub(crate) struct SystemNote {
    errors: i64,
    /// The seed and the place in its stream.
    random: Option<(i64, crate::random::Place)>,
}

impl System {
    pub(crate) fn note(&self) -> SystemNote {
        SystemNote {
            errors: self.errors.get(),
            random: Some((self.seed, self.random.borrow().place())),
        }
    }
    pub(crate) fn resume(&mut self, note: &SystemNote) -> Result<()> {
        self.errors.set(note.errors);
        if let Some((seed, place)) = &note.random {
            self.seed = *seed;
            *self.random.get_mut() = crate::random::Generator::at(place)
                .ok_or_else(|| Diagnostic::eval(0, "Invalid state of the random numbers"))?;
        }
        Ok(())
    }
    pub(crate) fn elapsed(&self) -> f64 {
        #[cfg(any(not(target_family = "wasm"), target_os = "wasi"))]
        {
            self.start.elapsed().as_secs_f64()
        }
        #[cfg(all(target_family = "wasm", not(target_os = "wasi")))]
        {
            0.
        }
    }
    fn sample(&self, name: &str) -> Option<f64> {
        #[cfg(feature = "native")]
        use opengams_native::clock;
        match name {
            #[cfg(any(not(target_family = "wasm"), target_os = "wasi"))]
            "timeelapsed" => Some(self.start.elapsed().as_secs_f64()),
            #[cfg(feature = "native")]
            "timeexec" => Some(clock::cpu_seconds()? - self.cpu?),
            #[cfg(feature = "native")]
            "heapsize" => clock::peak_megabytes(),
            #[cfg(all(
                feature = "native",
                any(not(target_family = "wasm"), target_os = "wasi")
            ))]
            "jnow" => {
                let now = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .ok()?;
                Some(
                    now.as_secs_f64() / 86400.
                        + crate::calendar::EPOCH
                        + clock::utc_offset(now.as_secs())? / 86400.,
                )
            }
            // One number for the whole job.
            #[cfg(all(
                feature = "native",
                any(not(target_family = "wasm"), target_os = "wasi")
            ))]
            "jstart" => {
                if self.began.get().is_none() {
                    let now = self.sample("jnow")?;
                    self.began.set(Some(now - self.elapsed() / 86400.));
                }
                self.began.get()
            }
            _ => None,
        }
    }
    pub(super) fn set(&mut self, name: &str, value: f64, line: usize) -> Result<()> {
        if !value.is_finite() || value.abs() >= i64::MAX as f64 {
            return Err(Diagnostic::gap(
                line,
                format!("{name} outside supported integer range"),
            ));
        }
        if name == "execerror" {
            self.errors.set(value as i64);
        } else {
            self.seed = value as i64;
            *self.random.get_mut() = crate::random::Generator::new(self.seed.unsigned_abs());
        }
        Ok(())
    }
    pub(super) fn errors(&self) -> f64 {
        self.errors.get() as f64
    }
    pub(crate) fn count_error(&self) {
        self.errors.set(self.errors.get().saturating_add(1));
    }
    pub(crate) fn check(&self, line: usize) -> Result<()> {
        if self.errors.get() > 0 {
            Err(Diagnostic::eval(
                line,
                format!("{} execution error(s) (see the log)", self.errors.get()),
            ))
        } else {
            Ok(())
        }
    }
}
impl Runtime<'_> {
    pub(crate) fn system_read(&self, name: &str, line: usize) -> Result<f64> {
        if let Some(inputs) = &self.options.system_inputs {
            let i = self.system.next.get();
            let Some((expected, value)) = inputs.get(i) else {
                return Err(Diagnostic::gap(
                    line,
                    format!("unexpected read of {name} during replay"),
                ));
            };
            if name != expected {
                return Err(Diagnostic::gap(
                    line,
                    format!("expected a read of {expected} before {name} during replay"),
                ));
            }
            self.system.next.set(i + 1);
            return Ok(*value);
        }
        self.system
            .sample(name)
            .ok_or_else(|| Diagnostic::gap(line, format!("{name} unavailable on this host")))
    }
    pub(super) fn finish_system(&self) -> Result<()> {
        self.system.check(0)?;
        if self
            .options
            .system_inputs
            .as_ref()
            .is_some_and(|s| self.system.next.get() != s.len())
            || self
                .options
                .solve_times
                .as_ref()
                .is_some_and(|s| self.loads != s.len())
        {
            return Err(Diagnostic::gap(
                self.program
                    .statements
                    .last()
                    .map_or(1, crate::ast::Statement::line),
                "unconsumed host readings in replay",
            ));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, run};
    use serde_json::json;
    #[test]
    fn replay_checks_each_external_read() {
        let mut job = Job {
            source: "scalar a,b; a=timeElapsed; b=timeExec;".into(),
            options: Options {
                system_inputs: Some(vec![("timeelapsed".into(), 2.0), ("timeexec".into(), 1.5)]),
                ..Default::default()
            },
        };
        let res = run(&job);
        assert_eq!(
            res["state"]["params"]["a"]["records"],
            json!([[[], 2.0]]),
            "{res}"
        );
        job.source = "scalar a; a=timeExec;".into();
        assert_eq!(run(&job)["unsupported"]["line"], 1);
        job.source = "scalar a; a=timeElapsed;".into();
        assert_eq!(run(&job)["unsupported"]["line"], 1);
    }
    #[test]
    fn execution_error_and_seed_are_job_local() {
        let result = run(&Job {
            source: "scalar a,b;execError=3;a=execError; execError=0;execseed=12;b=execseed;"
                .into(),
            ..Default::default()
        });
        assert_eq!(
            result["state"]["params"]["a"]["records"][0][1], 3.,
            "{result}"
        );
        assert_eq!(result["state"]["params"]["b"]["records"][0][1], 12.);
        let result = run(&Job {
            source: "execError=3;".into(),
            ..Default::default()
        });
        assert_eq!(
            result["error"]["message"],
            "3 execution error(s) (see the log)"
        );
    }
}
