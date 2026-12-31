//! IPOPT and its LAPACK serve one solve at a time. The time that a solve
//! waits for its turn is not its own, so a caller with a time limit can ask
//! for it here.
use std::cell::RefCell;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

thread_local! {
    static CURRENT: RefCell<Option<Arc<Turns>>> = const { RefCell::new(None) };
}
/// Whether a solve that has the libraries was given up. They never come back.
static LOST: AtomicBool = AtomicBool::new(false);

#[derive(Default)]
struct State {
    waited: Duration,
    since: Option<Instant>,
    /// The solve has the libraries, or had them.
    served: bool,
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
    /// The time so far. Nothing once no turn can come any more.
    pub fn waited(&self) -> Duration {
        if LOST.load(Ordering::Acquire) {
            return Duration::ZERO;
        }
        let state = self.state();
        state.waited + state.since.map_or(Duration::ZERO, |t| t.elapsed())
    }
    /// The caller does not wait for this solve any longer.
    pub fn give_up(&self) {
        if self.state().served {
            LOST.store(true, Ordering::Release);
        }
    }
}

/// Call `lock`, which waits for the libraries.
#[cfg(any(unix, windows, test))]
pub(crate) fn wait<T>(lock: impl FnOnce() -> T) -> T {
    let turns = CURRENT.with_borrow(Clone::clone);
    let Some(turns) = turns else {
        return lock();
    };
    turns.state().since = Some(Instant::now());
    let out = lock();
    let mut state = turns.state();
    if let Some(start) = state.since.take() {
        state.waited += start.elapsed();
    }
    state.served = true;
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_time_before_a_turn_counts() {
        let turns = Arc::new(Turns::default());
        turns.clone().follow();
        let pause = Duration::from_millis(20);
        wait(|| {
            std::thread::sleep(pause);
            assert!(turns.waited() >= pause);
        });
        let waited = turns.waited();
        assert!(waited >= pause);
        std::thread::sleep(pause);
        assert_eq!(turns.waited(), waited);
    }
}
