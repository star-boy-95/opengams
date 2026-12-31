//! The worker queue holds only generated Rust models. In particular a
//! worker cannot consult the interpreter after the next statement runs.
use super::{Answer, Task};
use crate::clock::Instant;
use crate::error::{Diagnostic, Result};
use crate::guard;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, mpsc};
use std::thread::{self, JoinHandle};
use std::time::Duration;

pub(super) struct Work {
    pub id: u64,
    pub task: Task,
    pub deleted: Arc<AtomicBool>,
}

type Completed = (u64, Answer);

pub(super) struct Pool {
    pub limit: usize,
    tx: Option<mpsc::Sender<Work>>,
    queue: Arc<Mutex<mpsc::Receiver<Work>>>,
    send: mpsc::Sender<Completed>,
    receive: mpsc::Receiver<Completed>,
    stopping: Arc<AtomicBool>,
    workers: Vec<JoinHandle<()>>,
}

impl Pool {
    pub fn new(limit: usize) -> Self {
        let (tx, queue) = mpsc::channel();
        let (send, receive) = mpsc::channel();
        Self {
            limit,
            tx: Some(tx),
            queue: Arc::new(Mutex::new(queue)),
            send,
            receive,
            stopping: Arc::new(AtomicBool::new(false)),
            workers: Vec::new(),
        }
    }

    pub fn submit(&mut self, work: Work) -> Result<()> {
        let line = work.task.s.line;
        if self.workers.len() < self.limit {
            let inputs = self.queue.clone();
            let results = self.send.clone();
            let stopping = self.stopping.clone();
            let worker = thread::Builder::new()
                .name("opengams-solve".into())
                .spawn(move || {
                    // A fresh worker owns its first submission at creation.
                    // Give up only work still waiting in the shared queue on
                    // shutdown. Otherwise an immediate program exit can lose
                    // even the first worker's solver diagnostic.
                    let mut first = Some(work);
                    loop {
                        let job = if let Some(submission) = first.take() {
                            submission
                        } else {
                            let Ok(queued) =
                                inputs.lock().unwrap_or_else(|e| e.into_inner()).recv()
                            else {
                                break;
                            };
                            if stopping.load(Ordering::Acquire) {
                                break;
                            }
                            queued
                        };
                        if job.deleted.load(Ordering::Acquire) {
                            continue;
                        }
                        let started = Instant::now();
                        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                            let Task {
                                s,
                                p,
                                constants,
                                solver,
                                ..
                            } = &job.task;
                            let model = (p.clone(), constants.clone());
                            guard::solve(solver, s, model.0, model.1).map_or_else(
                                || Ok(guard::stopped(solver, p)),
                                |(result, ..)| result,
                            )
                        }))
                        .unwrap_or_else(|_| {
                            Err(Diagnostic::gap(
                                job.task.s.line,
                                "asynchronous solver failed internally",
                            ))
                        });
                        let answer = Answer {
                            solved: started.elapsed().as_secs_f64(),
                            task: job.task,
                            result,
                        };
                        if results.send((job.id, answer)).is_err() {
                            break;
                        }
                    }
                })
                .map_err(|e| Diagnostic::gap(line, format!("cannot start solver worker: {e}")))?;
            self.workers.push(worker);
            return Ok(());
        }
        let failure = || Diagnostic::gap(line, "cannot submit to a closed solve pool");
        self.tx
            .as_ref()
            .ok_or_else(failure)?
            .send(work)
            .map_err(|_| failure())
    }

    pub fn next(&self) -> Option<Completed> {
        self.receive.try_recv().ok()
    }

    pub fn wait(&self, duration: Duration) -> Option<Completed> {
        self.receive.recv_timeout(duration).ok()
    }

    // Changing the requested concurrency drains previous submissions.
    // Leaving the program instead skips those which have not started.
    pub fn close(&mut self, cancel: bool) {
        self.stopping.store(cancel, Ordering::Release);
        self.tx.take();
        for worker in self.workers.drain(..) {
            let _ = worker.join();
        }
    }
}

impl Drop for Pool {
    fn drop(&mut self) {
        self.close(true);
    }
}

#[cfg(all(test, feature = "native"))]
mod tests {
    use crate::{Job, run};

    #[test]
    fn closing_immediately_preserves_the_error_of_a_dispatched_solve() {
        let job = Job {
            source: "variable x; equation e; e..x=e=1; model m/all/;
                    option lp=nosuch, threadsasync=1; m.solvelink=6;
                    solve m using lp min x;"
                .into(),
            ..Default::default()
        };
        let out = run(&job);
        assert!(
            out["state"]["log"][0]
                .as_str()
                .is_some_and(|s| s.contains("m (handle 1: Unknown solver 'nosuch'")),
            "{out}"
        );
        assert_eq!(out["solves"].as_array().map(Vec::len), Some(0));
    }
}
