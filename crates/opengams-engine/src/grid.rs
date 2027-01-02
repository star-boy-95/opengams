//! Asynchronous solve handles. Submission freezes an entire generated
//! model. Only collection writes symbol fields. Repeated collection
//! restores those fields but adds no second solve record.
mod functions;
mod host;
mod pool;
mod projection;
mod schedule;
use crate::ast::{Exchange, Solve};
use crate::error::{Diagnostic, Result};
use crate::generate::Problem;
use crate::model::Solver;
use crate::proof::Decisions;
use crate::results::Solution;
use crate::runtime::Runtime;
pub(crate) use functions::{function, in_equation, ready_operand};
use host::Remote;
use pool::{Pool, Work};
use std::collections::BTreeMap;
use std::rc::Rc;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

pub(crate) fn asynchronous(link: u8) -> bool {
    matches!(link, 3 | 4 | 6 | 7)
}

pub(crate) fn ignore_fixed_options(options: &std::collections::BTreeMap<String, f64>) -> bool {
    options.get("holdfixed").is_some_and(|&n| n != 0.)
        && options
            .get("solvelink")
            .is_some_and(|&n| asynchronous(n as u8))
        && options.get("holdfixedasync").is_none_or(|&n| n == 0.)
}

pub(crate) fn ignore_fixed(p: &Problem) -> bool {
    ignore_fixed_options(&p.options)
}

#[derive(Clone)]
pub(crate) struct Task {
    pub s: Solve,
    pub p: Problem,
    pub constants: Decisions,
    pub solver: Solver,
    pub generated: f64,
    pub sequence: f64,
}

struct Answer {
    task: Task,
    result: Result<Solution>,
    solved: f64,
}

impl Answer {
    fn clock(&self) -> [f64; 2] {
        [self.task.generated, self.solved]
    }
}

struct Entry {
    model: String,
    link: u8,
    deleted: Arc<AtomicBool>,
    answer: Option<Rc<Answer>>,
    hidden: bool,
    collected: bool,
    reported: bool,
}

impl Entry {
    fn status(&self) -> u8 {
        if self.hidden {
            return 1;
        }
        match &self.answer {
            None => 1,
            Some(a) if a.result.is_ok() => 2,
            _ => 3,
        }
    }
}

struct Load {
    answer: Rc<Answer>,
    record: bool,
}

#[derive(Default)]
pub(crate) struct Grid {
    controlled: bool,
    pool: Option<Pool>,
    /// In place of the pool, if the caller solves.
    host: Option<Remote>,
    last: u64,
    jobs: BTreeMap<u64, Entry>,
    pending: Vec<Load>,
    messages: Vec<String>,
}

impl Grid {
    fn received(&mut self, id: u64, answer: Answer) -> Result<()> {
        if let Some(entry) = self.jobs.get_mut(&id) {
            if let Err(e) = &answer.result
                && e.kind == "Unsupported"
            {
                return Err(e.clone());
            }
            entry.answer = Some(Rc::new(answer));
        }
        Ok(())
    }

    fn poll(&mut self) -> Result<()> {
        while let Some((id, answer)) = self.pool.as_ref().and_then(Pool::next) {
            self.received(id, answer)?;
        }
        self.ask(Some(0.))
    }

    fn ask(&mut self, seconds: Option<f64>) -> Result<()> {
        if let Some(host) = &mut self.host {
            for (id, answer) in host.answers(seconds)? {
                self.received(id, answer)?;
            }
        }
        Ok(())
    }

    /// How many solves can be at work in the background.
    pub(crate) fn workers(&self) -> usize {
        self.pool.as_ref().map_or(0, |p| p.limit)
    }

    fn stop(&mut self, cancel: bool) -> Result<()> {
        if let Some(mut pool) = self.pool.take() {
            pool.close(cancel);
            while let Some((id, answer)) = pool.next() {
                self.received(id, answer)?;
            }
        }
        if cancel {
            self.ask(None)?;
        }
        Ok(())
    }

    /// The host has started it already.
    fn started(&mut self, task: Task, link: u8, caller: Rc<dyn crate::host::Host>) -> u64 {
        self.last += 1;
        let model = task.s.name.clone();
        self.host
            .get_or_insert_with(|| Remote::new(caller))
            .started(self.last, task);
        self.jobs.insert(
            self.last,
            Entry {
                model,
                link,
                deleted: Arc::default(),
                answer: None,
                hidden: self.controlled,
                collected: false,
                reported: false,
            },
        );
        self.last
    }

    fn start(&mut self, task: Task, link: u8, limit: usize) -> Result<u64> {
        if cfg!(target_family = "wasm") {
            return Err(Diagnostic::gap(
                task.s.line,
                "this target cannot start solver threads",
            ));
        }
        if self.pool.as_ref().is_some_and(|p| p.limit != limit) {
            self.stop(false)?;
        }
        let id = self.last + 1;
        let model = task.s.name.clone();
        let deleted = Arc::new(AtomicBool::new(false));
        self.pool
            .get_or_insert_with(|| Pool::new(limit))
            .submit(Work {
                id,
                task,
                deleted: deleted.clone(),
            })?;
        self.jobs.insert(
            id,
            Entry {
                model,
                link,
                deleted,
                answer: None,
                hidden: self.controlled,
                collected: false,
                reported: false,
            },
        );
        self.last = id;
        Ok(id)
    }

    fn ready(
        &mut self,
        runtime: &Runtime<'_>,
        handles: &[f64],
        seconds: f64,
        line: usize,
    ) -> Result<f64> {
        if seconds.is_nan() || seconds < 0. {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "readyCollect() cannot wait {} seconds",
                    functions::g(seconds)
                ),
            ));
        }
        if handles.is_empty() {
            return Ok(2.);
        }
        if !handles.iter().copied().all(functions::valid) {
            return Ok(3.);
        }
        let ids = handles
            .iter()
            .map(|&x| x as u64)
            .filter(|id| self.jobs.contains_key(id))
            .collect::<Vec<_>>();
        let Some(first) = ids.first() else {
            return Ok(1.);
        };
        let completed = if self.controlled {
            self.wait_scheduled(runtime, &ids, seconds, line)?
        } else {
            self.wait_for(&ids, seconds, line)?
        };
        Ok(if completed {
            0.
        } else if self.jobs[first].link == 6 {
            4.
        } else {
            5.
        })
    }

    fn wait_for(&mut self, ids: &[u64], seconds: f64, line: usize) -> Result<bool> {
        let started = Instant::now();
        self.poll()?;
        loop {
            if ids.iter().any(|id| self.jobs[id].answer.is_some()) {
                return Ok(true);
            }
            let left = seconds - started.elapsed().as_secs_f64();
            if left <= 0. {
                return Ok(false);
            }
            if self.host.is_some() {
                self.ask(Some(left.min(60.)))?;
                continue;
            }
            let pool = self
                .pool
                .as_ref()
                .ok_or_else(|| Diagnostic::gap(line, "no active solve pool"))?;
            if let Some((id, answer)) = pool.wait(Duration::from_secs_f64(left.min(60.))) {
                self.received(id, answer)?;
            }
        }
    }

    fn collect(&mut self, id: u64) -> Result<f64> {
        let Some(job) = self.jobs.get_mut(&id).filter(|job| !job.hidden) else {
            return Ok(0.);
        };
        let Some(answer) = job.answer.as_ref() else {
            return Ok(0.);
        };
        if let Err(e) = &answer.result {
            if !job.reported {
                self.messages.push(format!(
                    "*** handleCollect: the solve of {} (line {}) failed: {}",
                    job.model, answer.task.s.line, e.message
                ));
                job.reported = true;
            }
            return Ok(0.);
        }
        self.pending.push(Load {
            answer: answer.clone(),
            record: !job.collected,
        });
        job.collected = true;
        Ok(1.)
    }

    fn delete(&mut self, handle: f64) -> Result<f64> {
        if !functions::valid(handle) {
            self.messages.push(format!(
                "*** handleDelete({}): not a handle",
                functions::g(handle)
            ));
            return Ok(1.);
        }
        let Some(job) = self.jobs.remove(&(handle as u64)) else {
            return Ok(2.);
        };
        job.deleted.store(true, Ordering::Release);
        if let Some(host) = &mut self.host {
            host.forget(handle as u64)?;
        }
        Ok(0.)
    }

    fn resubmit(&mut self, handle: f64) -> Result<f64> {
        let id = handle as u64;
        let (code, why) = if !functions::valid(handle) {
            (1., "not a handle")
        } else if let Some(entry) = self.jobs.get_mut(&id) {
            if !entry.hidden
                && let Some(answer) = &entry.answer
                && (self.pool.is_some() || self.host.is_some())
            {
                let task = answer.task.clone();
                if let Some(host) = &mut self.host {
                    host.again(id, task)?;
                } else if let Some(pool) = &mut self.pool {
                    pool.submit(Work {
                        id,
                        task,
                        deleted: entry.deleted.clone(),
                    })?;
                }
                entry.answer = None;
                entry.hidden = self.controlled;
                entry.reported = false;
                entry.collected = false;
                return Ok(0.);
            }
            (3., "still running")
        } else {
            (2., "unknown handle")
        };
        self.messages
            .push(format!("*** handleSubmit({}): {why}", functions::g(handle)));
        Ok(code)
    }
}

impl Runtime<'_> {
    pub(crate) fn submit(&mut self, task: Task, link: u8) -> Result<()> {
        let n = self.settings.get("threadsasync").copied().unwrap_or(-1.) as i64;
        let cores = std::thread::available_parallelism().map_or(1, |n| n.get()) as i64;
        let workers = if n > 0 { n } else { (cores + n).max(1) };
        // Do not let a user-provided option allocate an unbounded pool.
        let limit = workers.min(128) as usize;
        let s = task.s.clone();
        let sequence = task.sequence;
        let caller = self.options.caller.clone();
        let id = if let Some(caller) = caller.filter(|_| self.options.callbacks.solve) {
            let id = self.grid.get_mut().last + 1;
            self.ask_background(&s, &task.p, task.solver.requested(), id, limit)?;
            self.grid.get_mut().started(task, link, caller)
        } else {
            self.grid.get_mut().start(task, link, limit)?
        };
        self.submitted(&s, id as f64, sequence)?;
        if matches!(link, 4 | 7) {
            let mut grid = self.grid.borrow_mut();
            grid.ready(self, &[id as f64], f64::INFINITY, s.line)?;
            let answer = grid
                .jobs
                .get(&id)
                .and_then(|job| job.answer.as_ref())
                .ok_or_else(|| Diagnostic::gap(s.line, "no result for synchronous collection"))?;
            answer.result.as_ref().map_err(Clone::clone)?;
            grid.collect(id)?;
            self.has_pending_grid.set(!grid.pending.is_empty());
            drop(grid);
            self.flush_grid()?;
        }
        Ok(())
    }

    pub(crate) fn load_handle(&mut self, stmt: &Exchange) -> Result<()> {
        let invalid =
            || Diagnostic::eval(stmt.line, "execute_loadhandle needs the name of one model");
        let [item] = stmt.items.as_slice() else {
            return Err(invalid());
        };
        let name = item.target.to_ascii_lowercase();
        let model = self.models.list.get(&name).ok_or_else(invalid)?;
        if !stmt.filename.is_empty() || !item.source.eq_ignore_ascii_case(&name) {
            return Err(invalid());
        }
        if self.check_only {
            return Ok(());
        }
        let handle = model.results.get("handle").copied().unwrap_or_default();
        let mut grid = self.grid.borrow_mut();
        grid.poll()?;
        let id = if functions::valid(handle) {
            handle as u64
        } else {
            0
        };
        grid.observe(self, id, stmt.line)?;
        let message = match grid.jobs.get(&id).filter(|_| functions::valid(handle)) {
            None => "is unknown".to_owned(),
            Some(job) if job.model != name => format!("belongs to model {}", job.model),
            Some(job) if job.status() == 1 => "is not ready yet: wait with readyCollect".into(),
            Some(job) => {
                if let Some(answer) = &job.answer
                    && let Err(error) = &answer.result
                {
                    return Err(Diagnostic::eval(
                        stmt.line,
                        format!("execute_loadhandle: the solve failed: {}", error.message),
                    ));
                }
                grid.collect(id)?;
                self.has_pending_grid.set(!grid.pending.is_empty());
                drop(grid);
                return self.flush_grid();
            }
        };
        Err(Diagnostic::eval(
            stmt.line,
            format!(
                "execute_loadhandle: {name}.handle = {} {message}",
                functions::g(handle)
            ),
        ))
    }

    pub(crate) fn flush_grid(&mut self) -> Result<()> {
        let grid = self.grid.get_mut();
        self.log.extend(grid.messages.drain(..));
        let pending = std::mem::take(&mut grid.pending);
        self.has_pending_grid.set(false);
        for load in pending {
            let a = load.answer;
            let result = a.result.as_ref().map_err(Clone::clone)?;
            self.accept(
                &a.task.s,
                &a.task.p,
                result,
                a.clock(),
                load.record,
                a.task.sequence,
            )?;
        }
        Ok(())
    }

    pub(crate) fn finish_grid(&mut self) -> Result<()> {
        let grid = self.grid.get_mut();
        grid.stop(true)?;
        let mut left = Vec::new();
        let mut n = 0;
        for (id, job) in &grid.jobs {
            if !(job.collected || job.reported) {
                n += 1;
                if n <= 5 {
                    let why = job
                        .answer
                        .as_ref()
                        .and_then(|a| a.result.as_ref().err())
                        .map_or_else(String::new, |e| format!(": {}", e.message));
                    left.push(format!("{} (handle {id}{why})", job.model));
                }
            }
        }
        if n > 0 {
            self.log.push(format!(
                "{n} asynchronous solve(s) ended without handleCollect: {}{}",
                left.join(", "),
                if n > 5 { ", ..." } else { "" }
            ));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;

    fn eval(script: &str) -> serde_json::Value {
        run(&Job {
            source: script.into(),
            ..Job::default()
        })
    }

    #[test]
    fn invalid_handles_count_errors_and_invalid_wait_does_not_block() {
        let v = eval(
            "set i /a,b/; parameter none(i), bad(i) /a 1.5/;scalar a1,a2,a3,a4,err;
        a1=readyCollect(none); a2=readyCollect(bad,0);a3=handleDelete(0);a4=handleSubmit(77);
        err=execerror; execerror=0;",
        );
        let p = &v["state"]["params"];
        for (name, value) in [("a1", 2.), ("a2", 3.), ("a3", 1.), ("a4", 2.), ("err", 2.)] {
            assert_eq!(p[name]["records"][0][1], value, "{v}");
        }
        assert_eq!(
            v["state"]["log"],
            json!([
                "*** handleDelete(0): not a handle",
                "*** handleSubmit(77): unknown handle"
            ])
        );
        let v = eval("scalar a; a=readyCollect(a,-1);");
        assert_eq!(
            v["error"]["message"], "readyCollect() cannot wait -1 seconds",
            "{v}"
        );
    }

    #[test]
    #[cfg(feature = "native")]
    fn collected_data_belongs_to_the_submission_and_reloading_does_not_add_a_record() {
        let v = eval(
            "scalar k /3/, h, before, x1, seen, again, status;
        variable x; equation e;e..x=e=k;model m/all/; option lp=simplex, threadsasync=1;
        x.l=42;m.solvelink=3;solve m using lp min x;h=m.handle;
        k=9;before=x.l; solve m using lp min x;
        status=readycollect(h);x1=handlecollect(h)+x.l;seen=m.number;
        x.l=99; again=handlecollect(h); status=readycollect(m.handle);
        execute_loadhandle m;",
        );
        let p = &v["state"]["params"];
        for (name, n) in [("before", 42.), ("x1", 4.), ("seen", 2.), ("again", 1.)] {
            assert_eq!(p[name]["records"][0][1], n, "{v}");
        }
        assert_eq!(v["solves"].as_array().map(Vec::len), Some(2), "{v}");
        assert_eq!(v["solves"][0]["objective"], 3.);
        assert_eq!(v["solves"][1]["objective"], 9.);
        assert_eq!(v["state"]["vars"]["x"]["level"][0][1], 9.);
        assert_eq!(v["state"]["models"]["m"]["results"]["handle"], 2.);
    }

    #[test]
    #[cfg(feature = "native")]
    fn resubmitting_and_deleting_a_simulated_solve() {
        let v=eval("scalar h,r,got,deleted;variable x;equation e;e..x=e=7;model m/all/;
            option lp=simplex, solvelink=7; solve m using lp min x;
            h=m.handle; r=handlesubmit(h); r=readycollect(h);got=handlecollect(h);deleted=handledelete(h);");
        assert_eq!(v["solves"].as_array().map(Vec::len), Some(2), "{v}");
        assert_eq!(v["state"]["log"], json!([]));
        assert_eq!(v["state"]["params"]["got"]["records"][0][1], 1.);
    }
}
