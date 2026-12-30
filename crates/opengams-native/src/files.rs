//! What the standard library does not tell about a file on every system.
use std::io::Result;
use std::path::Path;

/// The number of names (hard links) of a file.
#[cfg(unix)]
pub fn links(path: &Path) -> Result<u64> {
    Ok(std::os::unix::fs::MetadataExt::nlink(&path.metadata()?))
}

#[cfg(windows)]
pub fn links(path: &Path) -> Result<u64> {
    use std::ffi::{c_int, c_void};
    use std::os::windows::io::AsRawHandle;

    #[link(name = "kernel32")]
    unsafe extern "system" {
        // BY_HANDLE_FILE_INFORMATION has 13 fields of 32 bits. The number
        // of links is the eleventh.
        fn GetFileInformationByHandle(file: *mut c_void, info: *mut [u32; 13]) -> c_int;
    }
    let file = std::fs::File::open(path)?;
    let mut info = [0; 13];
    // SAFETY: the open handle and the output live through the call.
    if unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) } == 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(info[10].into())
}

#[cfg(not(any(unix, windows)))]
pub fn links(_path: &Path) -> Result<u64> {
    Err(std::io::ErrorKind::Unsupported.into())
}

#[cfg(all(test, any(unix, windows)))]
mod tests {
    #[test]
    fn counts_names() {
        let folder = std::env::temp_dir().join(format!("og-links-{}", std::process::id()));
        std::fs::create_dir(&folder).unwrap();
        let [a, b] = ["a", "b"].map(|n| folder.join(n));
        std::fs::write(&a, "x").unwrap();
        assert_eq!(super::links(&a).unwrap(), 1);
        std::fs::hard_link(&a, &b).unwrap();
        assert_eq!(super::links(&b).unwrap(), 2);
        std::fs::remove_dir_all(&folder).unwrap();
        assert!(super::links(&a).is_err());
    }
}
