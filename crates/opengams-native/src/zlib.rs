//! Byte-compatible GDX output when the host supplies zlib. Each block
//! has its own independent stream. Readers always use the portable codec.
#[cfg(target_os = "linux")]
mod system {
    use std::ffi::{c_int, c_ulong};
    use std::sync::OnceLock;

    type Compress = unsafe extern "C" fn(*mut u8, *mut c_ulong, *const u8, c_ulong, c_int) -> c_int;
    fn load() -> Option<Compress> {
        // SAFETY: the name and signature are fixed by the zlib 1 C ABI.
        // On success the library stays loaded for the life of the process.
        unsafe {
            let handle = libc::dlopen(c"libz.so.1".as_ptr(), libc::RTLD_LOCAL | libc::RTLD_NOW);
            if handle.is_null() {
                return None;
            }
            let ptr = libc::dlsym(handle, c"compress2".as_ptr());
            if ptr.is_null() {
                libc::dlclose(handle);
                return None;
            }
            Some(std::mem::transmute::<*mut libc::c_void, Compress>(ptr))
        }
    }

    pub fn block(raw: &[u8]) -> Option<Vec<u8>> {
        static FUNCTION: OnceLock<Option<Compress>> = OnceLock::new();
        let compress = (*FUNCTION.get_or_init(load))?;
        if raw.len() > 32768 {
            return None;
        }
        let mut out = vec![0; raw.len() + 128];
        let mut written = out.len() as c_ulong;
        // SAFETY: the slices are disjoint and alive throughout the call.
        // The sizes above fit uLong on every target, and compress2 is
        // required to respect destLen even on a buffer-size error.
        let code = unsafe {
            compress(
                out.as_mut_ptr(),
                &mut written,
                raw.as_ptr(),
                raw.len() as c_ulong,
                -1,
            )
        };
        if code != 0 || written as usize > out.len() {
            return None;
        }
        out.truncate(written as usize);
        Some(out)
    }
}

#[cfg(target_os = "linux")]
pub use system::block;

#[cfg(not(target_os = "linux"))]
pub fn block(_: &[u8]) -> Option<Vec<u8>> {
    None
}

#[cfg(test)]
mod tests {
    #[test]
    fn matches_python_and_rejects_oversize_blocks() {
        assert_eq!(super::block(&[1; 32769]), None);
        if let Some(v) = super::block(b"abc") {
            assert_eq!(v, [120, 156, 75, 76, 74, 6, 0, 2, 77, 1, 39]);
            assert!(super::block(&[255; 32768]).is_some());
        }
    }
}
