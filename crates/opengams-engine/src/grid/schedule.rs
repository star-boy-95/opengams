//! Replay can delay the visibility of an early answer, or wait for a
//! slower worker. No recording can supply an answer or mark it successful.
//! Without a schedule every completed job is immediately visible.
use super::{Diagnostic, Grid, Result, Runtime, functions};
use crate::Options;

impl Grid {
    pub(crate) fn new(options: &Options) -> Self {
        Self {
            controlled: options
                .system_inputs
                .as_ref()
                .is_some_and(|inputs| inputs.iter().any(|(key, _)| key.starts_with("grid."))),
            ..Self::default()
        }
    }

    fn release(&mut self, id: u64, line: usize) -> Result<()> {
        self.wait_for(&[id], f64::INFINITY, line)?;
        if let Some(job) = self.jobs.get_mut(&id) {
            job.hidden = false;
        }
        Ok(())
    }

    pub(super) fn observe(&mut self, runtime: &Runtime<'_>, id: u64, line: usize) -> Result<()> {
        if self.jobs.get(&id).is_some_and(|job| job.hidden) {
            match runtime.system_read(&format!("grid.poll.{id}"), line)? {
                0. => (),
                1. => self.release(id, line)?,
                _ => return Err(Diagnostic::gap(line, "invalid solver poll timing")),
            }
        }
        Ok(())
    }

    pub(super) fn wait_scheduled(
        &mut self,
        runtime: &Runtime<'_>,
        ids: &[u64],
        seconds: f64,
        line: usize,
    ) -> Result<bool> {
        if ids.iter().any(|id| !self.jobs[id].hidden) {
            return Ok(true);
        }
        let wake = runtime.system_read("grid.wait", line)?;
        if wake == 0. && seconds.is_finite() {
            return Ok(false);
        }
        if !functions::valid(wake) || !ids.contains(&(wake as u64)) {
            return Err(Diagnostic::gap(line, "unexpected solver wake-up in replay"));
        }
        self.release(wake as u64, line)?;
        Ok(true)
    }
}

#[cfg(all(test, feature = "native"))]
mod tests {
    use crate::{Job, Options, run};
    use serde_json::Value;

    fn controlled(body: &str, events: &[(&str, f64)]) -> Value {
        let job = Job {
            source: format!(
                "scalar k /3/, h, a,b,c,d; variable x; equation e; e..x=e=k;
                            model m/all/; option lp=simplex, threadsasync=1;
                            m.solvelink=3; solve m using lp min x; h=m.handle; {body}"
            ),
            options: Options {
                system_inputs: Some(
                    events
                        .iter()
                        .map(|(key, n)| (key.to_string(), *n))
                        .collect(),
                ),
                ..Default::default()
            },
        };
        run(&job)
    }

    #[test]
    fn early_answers_stay_hidden_and_waiting_for_a_later_job_keeps_its_own_solution() {
        let result = controlled(
            "k=8; solve m using lp min x;
             a=readyCollect(m.handle); execute_loadhandle m;
             b=handleStatus(h); c=readyCollect(h,0);d=handleCollect(h);",
            &[
                ("grid.wait", 2.),
                ("grid.poll.1", 0.),
                ("grid.wait", 0.),
                ("grid.poll.1", 1.),
            ],
        );
        let p = &result["state"]["params"];
        for (name, value) in [("b", 1.), ("c", 5.), ("d", 1.)] {
            assert_eq!(p[name]["records"][0][1], value, "{result}");
        }
        let solves = result["solves"].as_array().unwrap();
        assert_eq!(solves.len(), 2);
        assert_eq!(solves[0]["objective"], 8.);
        assert_eq!(solves[1]["objective"], 3.);
    }

    #[test]
    fn resubmitting_requires_another_wakeup() {
        let result = controlled(
            "a=readyCollect(h);b=handleCollect(h);a=handleSubmit(h);
             c=handleStatus(h);a=readyCollect(h);d=handleCollect(h);",
            &[("grid.wait", 1.), ("grid.poll.1", 0.), ("grid.wait", 1.)],
        );
        assert_eq!(
            result["state"]["params"]["c"]["records"][0][1], 1.,
            "{result}"
        );
        assert_eq!(result["solves"].as_array().map(Vec::len), Some(2));
    }

    #[test]
    fn impossible_wakeups_and_poll_values_are_rejected() {
        for n in [0., 1.5, 2., -1.] {
            assert!(
                controlled("a=readyCollect(h);", &[("grid.wait", n)])
                    .get("unsupported")
                    .is_some()
            );
        }
        for event in [("grid.poll.1", 2.), ("grid.poll.2", 1.)] {
            assert!(
                controlled("a=handleStatus(h);", &[event])
                    .get("unsupported")
                    .is_some()
            );
        }
    }
}
