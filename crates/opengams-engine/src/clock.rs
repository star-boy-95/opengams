//! The clock of a solve. It stands still while the solve waits for a library
//! in use by others, so that this time does not count for `resLim`.
use std::marker::PhantomData;
use std::ops::Add;
use std::time::Duration;

/// Without a clock on this system, no time passes.
#[cfg(target_family = "wasm")]
type Time = Duration;
#[cfg(not(target_family = "wasm"))]
type Time = std::time::Instant;

/// Like `std::time::Instant`, but each thread has its own time.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub(crate) struct Instant(Time, PhantomData<*const ()>);

impl Instant {
    pub fn now() -> Self {
        #[cfg(target_family = "wasm")]
        let now = Duration::ZERO;
        #[cfg(not(target_family = "wasm"))]
        let now = std::time::Instant::now();
        #[cfg(feature = "native")]
        let now = now - opengams_native::turn::waited();
        Self(now, PhantomData)
    }

    pub fn elapsed(self) -> Duration {
        Self::now().0 - self.0
    }

    /// None if the clock of this system does not go that far.
    pub fn checked_add(self, time: Duration) -> Option<Self> {
        Some(Self(self.0.checked_add(time)?, PhantomData))
    }
}

impl Add<Duration> for Instant {
    type Output = Self;
    fn add(self, time: Duration) -> Self {
        Self(self.0 + time, PhantomData)
    }
}
