//! One thread for the linear algebra below IPOPT, unless the environment
//! configures another number. The fronts of these sparse systems are too
//! small for more: they slow the solver down several times, and the last
//! digits of its iterates change from run to run.
use super::api::Ptr;
use std::ffi::CStr;
use std::sync::MutexGuard;

type Get = unsafe extern "C" fn() -> i32;
type Set = unsafe extern "C" fn(i32);

/// The runtimes that the library loaded and the environment left alone.
pub(super) struct Runtimes(Vec<(Get, Set)>);

impl Runtimes {
    /// SAFETY: the handle must be a live IPOPT library that is retained
    /// for the lifetime of the program, including its dependencies.
    pub(super) unsafe fn load(handle: Ptr) -> Self {
        let symbol = |name: &CStr| {
            // SAFETY: the caller keeps the handle alive.
            let p = unsafe { libc::dlsym(handle, name.as_ptr()) };
            (!p.is_null()).then_some(p)
        };
        let mut found = Vec::new();
        for (variable, get, set) in [
            (
                "OMP_NUM_THREADS",
                c"omp_get_max_threads",
                c"omp_set_num_threads",
            ),
            (
                "OPENBLAS_NUM_THREADS",
                c"openblas_get_num_threads",
                c"openblas_set_num_threads",
            ),
        ] {
            if std::env::var_os(variable).is_none()
                && let (Some(get), Some(set)) = (symbol(get), symbol(set))
            {
                // SAFETY: both functions have these documented signatures
                // in every version of OpenMP and OpenBLAS.
                found.push(unsafe {
                    (
                        std::mem::transmute::<Ptr, Get>(get),
                        std::mem::transmute::<Ptr, Set>(set),
                    )
                });
            }
        }
        Self(found)
    }
}

/// Holds the libraries for one caller and restores the thread counts.
pub(crate) struct Session {
    restore: Vec<(Set, i32)>,
    _busy: MutexGuard<'static, ()>,
}

impl Session {
    pub(super) fn new(runtimes: &Runtimes, busy: MutexGuard<'static, ()>) -> Self {
        let mut restore = Vec::new();
        for &(get, set) in &runtimes.0 {
            // SAFETY: loaded functions without preconditions. The guard
            // excludes every other caller of these libraries.
            unsafe {
                let before = get();
                if before > 1 {
                    set(1);
                    restore.push((set, before));
                }
            }
        }
        Self {
            restore,
            _busy: busy,
        }
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        for &(set, count) in self.restore.iter().rev() {
            // SAFETY: as above. The lock is released after this.
            unsafe { set(count) }
        }
    }
}
