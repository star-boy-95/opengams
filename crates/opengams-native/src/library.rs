//! Open an operator-selected library without searching the model directory.
use libloading::Library;
use std::path::Path;

/// SAFETY: the caller must trust the library and its dependencies.
pub(crate) unsafe fn open(path: &Path) -> Option<Library> {
    if !path.is_absolute() {
        return None;
    }
    #[cfg(windows)]
    {
        // LoadLibraryExW: DLL_LOAD_DIR for adjacent dependencies, SYSTEM32
        // for OS libraries. Do not consult cwd or the ambient PATH.
        use libloading::os::windows::{
            LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR, LOAD_LIBRARY_SEARCH_SYSTEM32, Library as Dll,
        };
        let flags = LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32;
        // SAFETY: the caller supplied a trusted absolute path.
        unsafe { Dll::load_with_flags(path, flags) }
            .ok()
            .map(Into::into)
    }
    #[cfg(unix)]
    {
        use libloading::os::unix::{Library as So, RTLD_LOCAL, RTLD_NOW};
        // SAFETY: the caller supplied a trusted absolute path.
        unsafe { So::open(Some(path), RTLD_LOCAL | RTLD_NOW) }
            .ok()
            .map(Into::into)
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn reject_relative() {
        // SAFETY: no loading may occur for a relative path.
        assert!(unsafe { super::open(std::path::Path::new("model.dll")) }.is_none());
    }
}
