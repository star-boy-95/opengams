//! A time limit that also holds while a solver library does not look at the
//! clock. A solve runs on another thread. If that does not come back in time,
//! the program goes on without it. No library can be stopped
//! from outside, so the thread stays until the process ends. It owns all
//! its data.
use crate::ast::Solve;
use crate::error::Result;
use crate::generate::Problem;
use crate::model::Solver;
use crate::proof::Decisions;
use crate::results::Solution;
use std::sync::{Mutex, PoisonError, mpsc};
use std::time::{Duration, Instant};

/// Only reserved, not used. The libraries expect that of a main thread.
const STACK: usize = 64 << 20;

/// A search ends at `reslim` by itself. Its last step, the checks and the
/// prices may need more.
fn allowed(p: &Problem) -> f64 {
    let limit = p.options.get("reslim").copied().unwrap_or(60.).max(0.);
    limit + limit.clamp(10., 60.)
}

type Work = Box<dyn FnOnce() + Send>;

/// Threads that wait for a solve. HiGHS needs over 1 ms to get ready on a new
/// thread, more than a small model takes.
static IDLE: Mutex<Vec<mpsc::Sender<Work>>> = Mutex::new(Vec::new());

fn thread() -> mpsc::Sender<Work> {
    let (send, receive) = mpsc::channel::<Work>();
    std::thread::Builder::new()
        .name("opengams-solver".into())
        .stack_size(STACK)
        .spawn(move || receive.into_iter().for_each(|work| work()))
        .expect("cannot start a thread for a solve");
    send
}

/// What `work` returns, or None if it takes longer. A panic goes on here.
/// The time that `work` waits for a library in use by others does not count.
fn within<T: Send + 'static>(seconds: f64, work: impl FnOnce() -> T + Send + 'static) -> Option<T> {
    #[cfg(feature = "native")]
    let turns = std::sync::Arc::new(opengams_native::turn::Turns::default());
    #[cfg(feature = "native")]
    let work = {
        let turns = turns.clone();
        move || {
            turns.follow();
            work()
        }
    };
    let idle = || IDLE.lock().unwrap_or_else(PoisonError::into_inner);
    let (send, receive) = mpsc::channel();
    let waiting = idle().pop();
    let thread = waiting.unwrap_or_else(thread);
    let work = std::panic::AssertUnwindSafe(work);
    // Nobody listens any more if it was too late.
    let work: Work = Box::new(move || {
        let _ = send.send(std::panic::catch_unwind(work));
    });
    thread.send(work).expect("a solver thread has ended");
    // A longer time does not fit into the clock of every system.
    let time = Duration::from_secs_f64(seconds.min(1e9));
    let start = Instant::now();
    let done = loop {
        #[cfg(feature = "native")]
        let time = time + turns.waited();
        let left = time.saturating_sub(start.elapsed());
        if left.is_zero() {
            #[cfg(feature = "native")]
            {
                turns.give_up();
                turns.join();
            }
            return None;
        }
        // Not less, or a solve that waits would keep this thread at work.
        match receive.recv_timeout(left.max(Duration::from_millis(50))) {
            Err(mpsc::RecvTimeoutError::Timeout) => (),
            done => break done.ok()?,
        }
    };
    idle().push(thread);
    #[cfg(feature = "native")]
    turns.join();
    Some(done.unwrap_or_else(|panic| std::panic::resume_unwind(panic)))
}

/// Solve, and return the model as well. None if the solve does not end.
pub(crate) fn solve(
    solver: &Solver,
    s: &Solve,
    mut p: Problem,
    constants: Decisions,
) -> Option<(Result<Solution>, Problem, Decisions)> {
    if cfg!(target_family = "wasm") {
        return Some((solver.solve(s, &mut p, &constants), p, constants));
    }
    let (solver, s) = (solver.clone(), s.clone());
    within(allowed(&p), move || {
        (solver.solve(&s, &mut p, &constants), p, constants)
    })
}

/// The outcome of a solve that did not end.
pub(crate) fn stopped(solver: &Solver, p: &Problem) -> Solution {
    let limit = p.options.get("reslim").copied().unwrap_or(60.);
    Solution {
        solver: solver.requested().unwrap_or("auto").into(),
        model_status: 14,
        solve_status: 3,
        message: format!(
            "Stopped: the solver did not react to its time limit of {limit} s (resLim). Another solver or a better \
             scaled model may help"
        ),
        ..Default::default()
    }
}

#[cfg(all(test, not(target_family = "wasm")))]
mod tests {
    use super::*;

    #[test]
    fn work_that_does_not_end_is_left_behind() {
        let (stop, stopped) = mpsc::channel::<()>();
        let work = move || stopped.recv().is_err();
        assert_eq!(within(0.05, work), None);
        drop(stop);
        assert_eq!(
            within(0., || std::thread::sleep(Duration::from_millis(200))),
            None
        );
        assert_eq!(within(60., || 7), Some(7));
        assert_eq!(within(f64::INFINITY, || 7), Some(7));
    }

    #[test]
    #[should_panic(expected = "a fault")]
    fn a_panic_is_not_a_time_limit() {
        within(60., || panic!("a fault"));
    }

    #[test]
    fn the_checks_after_a_search_have_time_as_well() {
        let mut p = crate::generate::Problem::default();
        for (limit, all) in [(0., 10.), (1., 11.), (30., 60.), (1e4, 10060.)] {
            p.options.insert("reslim".into(), limit);
            assert_eq!(allowed(&p), all);
        }
    }
}
