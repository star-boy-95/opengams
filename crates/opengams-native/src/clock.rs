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
#[cfg(windows)]
mod platform {
    use std::ffi::{c_int, c_void};

    /// 100 nanosecond steps in two 32-bit words, the low one first.
    type FileTime = [u32; 2];

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetCurrentProcess() -> *mut c_void;
        fn GetProcessTimes(
            process: *mut c_void,
            created: *mut FileTime,
            ended: *mut FileTime,
            kernel: *mut FileTime,
            user: *mut FileTime,
        ) -> c_int;
    }
    // The C runtime reads the time zone as Python does, including TZ.
    // The nine fields of struct tm are of type int.
    unsafe extern "C" {
        fn _localtime64_s(out: *mut [c_int; 9], time: *const i64) -> c_int;
        fn _mkgmtime64(time: *mut [c_int; 9]) -> i64;
    }

    pub fn cpu_seconds() -> Option<f64> {
        let [mut created, mut ended, mut kernel, mut user] = [FileTime::default(); 4];
        // SAFETY: the pseudo handle needs no release. The four outputs are
        // valid for the whole call.
        let ok = unsafe {
            GetProcessTimes(
                GetCurrentProcess(),
                &mut created,
                &mut ended,
                &mut kernel,
                &mut user,
            )
        };
        let steps = |[low, high]: FileTime| u64::from(high) << 32 | u64::from(low);
        (ok != 0).then(|| (steps(kernel) + steps(user)) as f64 * 1e-7)
    }

    /// The reference reports zero on Windows.
    pub fn peak_megabytes() -> Option<f64> {
        Some(0.)
    }

    pub fn utc_offset(seconds: u64) -> Option<f64> {
        let instant: i64 = seconds.try_into().ok()?;
        let mut time = [0; 9];
        // SAFETY: both functions use only the two valid pointers during the
        // call. The local time is read back as if it were UTC.
        let local = unsafe {
            if _localtime64_s(&mut time, &instant) != 0 {
                return None;
            }
            _mkgmtime64(&mut time)
        };
        (local != -1).then_some((local - instant) as f64)
    }
}
#[cfg(not(any(target_os = "linux", target_os = "macos", windows)))]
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

#[cfg(all(test, any(target_os = "linux", target_os = "macos", windows)))]
mod tests {
    #[test]
    fn process_and_time_zone() {
        let start = super::cpu_seconds().unwrap();
        assert!(cfg!(windows) || super::peak_megabytes().unwrap() > 0.);
        assert!(super::utc_offset(1_700_000_000).unwrap().abs() <= 86400.);
        assert!(super::cpu_seconds().unwrap() >= start);
    }
}
