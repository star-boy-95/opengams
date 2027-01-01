//! Memory that this process can still use. None means that the host does
//! not tell.
#[cfg(target_os = "linux")]
mod platform {
    use std::fs::read_to_string;
    use std::path::Path;

    fn field(text: &str, name: &str) -> Option<u64> {
        let line = text.lines().find_map(|l| l.strip_prefix(name))?;
        line.trim_start_matches(':')
            .split_whitespace()
            .next()?
            .parse()
            .ok()
    }

    /// What a control group leaves. Its page cache can be given back.
    fn group(dir: &Path) -> Option<u64> {
        let read = |name: &str| read_to_string(dir.join(name)).ok();
        let limit: u64 = read("memory.max")?.trim().parse().ok()?;
        let used: u64 = read("memory.current")?.trim().parse().ok()?;
        let cache = read("memory.stat")
            .and_then(|s| field(&s, "inactive_file "))
            .unwrap_or(0);
        Some(limit.saturating_sub(used.saturating_sub(cache)))
    }

    /// A container and every group above it can have a limit.
    fn groups() -> Option<u64> {
        let text = read_to_string("/proc/self/cgroup").ok()?;
        let path = text.lines().find_map(|l| l.strip_prefix("0::/"))?;
        let root = Path::new("/sys/fs/cgroup");
        let own = root.join(path);
        own.ancestors()
            .take_while(|d| d.starts_with(root))
            .filter_map(group)
            .min()
    }

    fn limit(resource: libc::__rlimit_resource_t, used: u64) -> Option<u64> {
        let mut limit = libc::rlimit {
            rlim_cur: 0,
            rlim_max: 0,
        };
        // SAFETY: getrlimit writes only to this valid struct.
        let ok = unsafe { libc::getrlimit(resource, &mut limit) } == 0;
        #[allow(clippy::unnecessary_cast)]
        let most = limit.rlim_cur as u64;
        (ok && limit.rlim_cur != libc::RLIM_INFINITY).then(|| most.saturating_sub(used))
    }

    pub fn available() -> Option<u64> {
        let machine = read_to_string("/proc/meminfo")
            .ok()
            .and_then(|s| field(&s, "MemAvailable"))
            .map(|kb| kb * 1024);
        let own = read_to_string("/proc/self/status").unwrap_or_default();
        let used = |name| field(&own, name).unwrap_or(0) * 1024;
        [
            machine,
            groups(),
            limit(libc::RLIMIT_AS, used("VmSize")),
            limit(libc::RLIMIT_DATA, used("VmData")),
        ]
        .into_iter()
        .flatten()
        .min()
    }

    #[cfg(test)]
    mod tests {
        #[test]
        fn fields_of_the_kernel_files() {
            let text = "MemFree:  12 kB\nMemAvailable:     345 kB\n";
            assert_eq!(super::field(text, "MemAvailable"), Some(345));
            assert_eq!(super::field(text, "MemTotal"), None);
            assert_eq!(super::field("inactive_file 7\n", "inactive_file "), Some(7));
        }
    }
}
#[cfg(target_os = "macos")]
mod platform {
    /// The memory of the machine. The system compresses and swaps before
    /// it refuses, so there is no lower number to read.
    pub fn available() -> Option<u64> {
        // SAFETY: sysconf takes no pointer.
        let (pages, size) = unsafe {
            (
                libc::sysconf(libc::_SC_PHYS_PAGES),
                libc::sysconf(libc::_SC_PAGESIZE),
            )
        };
        u64::try_from(pages)
            .ok()?
            .checked_mul(u64::try_from(size).ok()?)
            .filter(|&bytes| bytes > 0)
    }
}
#[cfg(windows)]
mod platform {
    use std::ffi::c_int;

    /// MEMORYSTATUSEX: its size and the load, then seven byte counts.
    #[repr(C)]
    struct Status {
        size: u32,
        load: u32,
        bytes: [u64; 7],
    }

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GlobalMemoryStatusEx(status: *mut Status) -> c_int;
    }

    pub fn available() -> Option<u64> {
        let mut status = Status {
            size: size_of::<Status>() as u32,
            load: 0,
            bytes: [0; 7],
        };
        // SAFETY: the struct has the size that its first field states.
        let ok = unsafe { GlobalMemoryStatusEx(&mut status) } != 0;
        // Physical memory that is free, and free addresses of the process.
        ok.then(|| status.bytes[1].min(status.bytes[5]))
    }
}
#[cfg(not(any(target_os = "linux", target_os = "macos", windows)))]
mod platform {
    pub fn available() -> Option<u64> {
        None
    }
}
pub use platform::available;

#[cfg(all(test, any(target_os = "linux", target_os = "macos", windows)))]
mod tests {
    #[test]
    fn there_is_memory_left() {
        assert!(super::available().unwrap() > 1 << 20);
    }
}
