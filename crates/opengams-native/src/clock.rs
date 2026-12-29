//! Process and civil clock readings for nullary system functions.
//! None means the host lacks that clock.
#[cfg(any(target_os = "linux", target_os = "macos"))]
mod platform {
    use std::mem::MaybeUninit;

    pub fn cpu_seconds() -> Option<f64> {
        let mut time = MaybeUninit::<libc::timespec>::uninit();
        // SAFETY: the OS writes a timespec through this valid pointer on success.
        let time = unsafe {
            if libc::clock_gettime(libc::CLOCK_PROCESS_CPUTIME_ID, time.as_mut_ptr()) != 0 {
                return None;
            }
            time.assume_init()
        };
        Some(time.tv_sec as f64 + (time.tv_nsec as f64) * 1e-9)
    }

    pub fn peak_megabytes() -> Option<f64> {
        let mut usage = MaybeUninit::<libc::rusage>::uninit();
        // SAFETY: getrusage initializes the struct on success. No pointer escapes.
        let usage = unsafe {
            if libc::getrusage(libc::RUSAGE_SELF, usage.as_mut_ptr()) != 0 {
                return None;
            }
            usage.assume_init()
        };
        let units = if cfg!(target_os = "macos") {
            1_048_576.
        } else {
            1024.
        };
        Some(usage.ru_maxrss as f64 / units)
    }

    pub fn utc_offset(seconds: u64) -> Option<f64> {
        let instant: libc::time_t = seconds.try_into().ok()?;
        let mut time = MaybeUninit::<libc::tm>::uninit();
        // SAFETY: localtime_r writes to the caller's own buffer, which is
        // read only on success. Only the numeric offset is returned.
        let time = unsafe {
            if libc::localtime_r(&instant, time.as_mut_ptr()).is_null() {
                return None;
            }
            time.assume_init()
        };
        Some(time.tm_gmtoff as f64)
    }
}
#[cfg(not(any(target_os = "linux", target_os = "macos")))]
mod platform {
    pub fn cpu_seconds() -> Option<f64> {
        None
    }
    pub fn peak_megabytes() -> Option<f64> {
        None
    }
    pub fn utc_offset(_: u64) -> Option<f64> {
        None
    }
}
pub use platform::*;

#[cfg(all(test, any(target_os = "linux", target_os = "macos")))]
mod tests {
    #[test]
    fn process_and_time_zone() {
        let start = super::cpu_seconds().unwrap();
        assert!(super::peak_megabytes().unwrap() > 0.);
        assert!(super::utc_offset(1_700_000_000).unwrap().abs() <= 86400.);
        assert!(super::cpu_seconds().unwrap() >= start);
    }
}
