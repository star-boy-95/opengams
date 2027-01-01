//! IPOPT and its LAPACK serve one solve at a time, as HiGHS before 1.16. The
//! time that a solve waits for its turn is not its own, so a caller with a
//! time limit can ask for it here.
use std::cell::{Cell, RefCell};
#[cfg(any(unix, windows, has_highs, test))]
use std::sync::LockResult;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

thread_local! {
    static CURRENT: RefCell<Option<Arc<Turns>>> = const { RefCell::new(None) };
    static WAITED: Cell<Duration> = const { Cell::new(Duration::ZERO) };
}
/// How many solves that were given up have a library. They may never come back.
static LOST: AtomicUsize = AtomicUsize::new(0);

/// What the current thread, and the solves it waited for, have waited so far.
pub fn waited() -> Duration {
    WAITED.get()
}

#[derive(Default)]
struct State {
    waited: Duration,
    since: Option<Instant>,
    /// The solve has a library now.
    served: bool,
    given_up: bool,
}

/// How long one solve has waited for its turns.
#[derive(Default)]
pub struct Turns(Mutex<State>);

impl Turns {
    /// Count what the current thread waits from now on.
    pub fn follow(self: Arc<Self>) {
        CURRENT.set(Some(self));
    }
    fn state(&self) -> std::sync::MutexGuard<'_, State> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }
    fn total(&self) -> Duration {
        let state = self.state();
        state.waited + state.since.map_or(Duration::ZERO, |t| t.elapsed())
    }
    /// The time so far. Nothing while no turn may come any more.
    pub fn waited(&self) -> Duration {
        if LOST.load(Ordering::Acquire) > 0 {
            return Duration::ZERO;
        }
        self.total()
    }
    /// The caller does not wait for this solve any longer.
    pub fn give_up(&self) {
        let mut state = self.state();
        state.given_up = true;
        if state.served {
            LOST.fetch_add(1, Ordering::AcqRel);
        }
    }
    /// The current thread has waited for this solve, so also for its turns.
    pub fn join(&self) {
        WAITED.set(WAITED.get() + self.total());
    }
}

/// A library that a solve has until this is dropped.
#[cfg(any(unix, windows, has_highs, test))]
pub(crate) struct Turn<T> {
    turns: Option<Arc<Turns>>,
    _lock: T,
}

#[cfg(any(unix, windows, has_highs, test))]
impl<T> Drop for Turn<T> {
    fn drop(&mut self) {
        if let Some(turns) = &self.turns {
            let mut state = turns.state();
            state.served = false;
            if state.given_up {
                LOST.fetch_sub(1, Ordering::AcqRel);
            }
        }
    }
}

/// Call `lock`, which waits for a library.
#[cfg(any(unix, windows, has_highs, test))]
pub(crate) fn wait<T>(lock: impl FnOnce() -> LockResult<T>) -> LockResult<Turn<T>> {
    let turns = CURRENT.with_borrow(Clone::clone);
    let start = Instant::now();
    if let Some(turns) = &turns {
        turns.state().since = Some(start);
    }
    let lock = lock();
    let time = start.elapsed();
    WAITED.set(WAITED.get() + time);
    if let Some(turns) = &turns {
        let mut state = turns.state();
        state.since = None;
        state.waited += time;
        state.served = true;
        if state.given_up {
            LOST.fetch_add(1, Ordering::AcqRel);
        }
    }
    match lock {
        Ok(_lock) => Ok(Turn { turns, _lock }),
        Err(e) => Err(PoisonError::new(Turn {
            turns,
            _lock: e.into_inner(),
        })),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // One test, as LOST belongs to the whole process.
    #[test]
    fn only_the_time_before_a_turn_counts() {
        let turns = Arc::new(Turns::default());
        turns.clone().follow();
        let pause = Duration::from_millis(20);
        let turn = wait(|| {
            std::thread::sleep(pause);
            assert!(turns.waited() >= pause);
            Ok(())
        });
        let time = turns.waited();
        assert!(time >= pause);
        std::thread::sleep(pause);
        assert_eq!((turns.waited(), waited()), (time, time));
        turns.join();
        assert_eq!(waited(), 2 * time);

        // Nobody else gets a turn before the one given up returns.
        let other = Turns::default();
        other.state().waited = pause;
        turns.give_up();
        assert_eq!(other.waited(), Duration::ZERO);
        drop(turn);
        assert_eq!(other.waited(), pause);
        let turn = wait(|| Ok(()));
        assert_eq!(other.waited(), Duration::ZERO);
        drop(turn);
        assert_eq!(other.waited(), pause);

        // One that is given up at its own work keeps nobody waiting.
        let own = Arc::new(Turns::default());
        own.clone().follow();
        drop(wait(|| Ok(())));
        own.give_up();
        assert_eq!(other.waited(), pause);
    }
}
