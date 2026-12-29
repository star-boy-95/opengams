//! IpStdCInterface ABI used by the opengams-ipopt wheel (32-bit
//! Index, double Number). Only a host-supplied absolute library path
//! can enable it. Loading is independent of the model's working directory.
use crate::Result;
use std::ffi::{CString, c_char, c_void};
use std::os::unix::ffi::OsStrExt;
use std::sync::OnceLock;

pub(super) type Ptr = *mut c_void;
type Real = *mut f64;
type Index = *mut i32;
type Objective = unsafe extern "C" fn(i32, Real, bool, Real, Ptr) -> bool;
type Rows = unsafe extern "C" fn(i32, Real, bool, i32, Real, Ptr) -> bool;
type Jacobian = unsafe extern "C" fn(i32, Real, bool, i32, i32, Index, Index, Real, Ptr) -> bool;
type Hessian = unsafe extern "C" fn(
    i32,
    Real,
    bool,
    f64,
    i32,
    Real,
    bool,
    i32,
    Index,
    Index,
    Real,
    Ptr,
) -> bool;
type Progress =
    unsafe extern "C" fn(i32, i32, f64, f64, f64, f64, f64, f64, f64, f64, i32, Ptr) -> bool;
type Create = unsafe extern "C" fn(
    i32,
    *const f64,
    *const f64,
    i32,
    *const f64,
    *const f64,
    i32,
    i32,
    i32,
    Objective,
    Rows,
    Objective,
    Jacobian,
    Hessian,
) -> Ptr;
type Solve = unsafe extern "C" fn(Ptr, Real, Real, Real, Real, Real, Real, Ptr) -> i32;
type Free = unsafe extern "C" fn(Ptr);
type StrOption = unsafe extern "C" fn(Ptr, *const c_char, *const c_char) -> bool;
type IntOption = unsafe extern "C" fn(Ptr, *const c_char, i32) -> bool;
type NumOption = unsafe extern "C" fn(Ptr, *const c_char, f64) -> bool;
type Intermediate = unsafe extern "C" fn(Ptr, Progress) -> bool;

pub(super) struct Api {
    pub lapack: Option<crate::dense::Lapack>,
    pub create: Create,
    pub solve: Solve,
    pub free: Free,
    pub string: StrOption,
    pub integer: IntOption,
    pub number: NumOption,
    pub intermediate: Intermediate,
}

static LIBRARY: OnceLock<Result<Api>> = OnceLock::new();
pub(super) fn api() -> Result<&'static Api> {
    LIBRARY.get_or_init(load).as_ref().map_err(|e| *e)
}

fn load() -> Result<Api> {
    let file = std::env::var_os("OPENGAMS_IPOPT_LIB")
        .ok_or("IPOPT unavailable: set OPENGAMS_IPOPT_LIB")?;
    if !std::path::Path::new(&file).is_absolute() {
        return Err("OPENGAMS_IPOPT_LIB must be an absolute path");
    }
    let path = CString::new(file.as_bytes()).map_err(|_| "invalid IPOPT path")?;
    // SAFETY: the operator explicitly supplies an ABI-compatible shared
    // object. The path is nul-terminated. Retain one handle for the
    // process lifetime so no cached symbol can outlive the library.
    let handle = unsafe { libc::dlopen(path.as_ptr(), libc::RTLD_NOW | libc::RTLD_LOCAL) };
    if handle.is_null() {
        return Err("cannot open the configured IPOPT library");
    }
    macro_rules! function {
        ($name:literal,$ty:ty) => {{
            // SAFETY: the names and corresponding function signatures are
            // those of the standard IPOPT C API. Check dlsym before casting.
            unsafe {
                let p = libc::dlsym(handle, $name.as_ptr());
                if p.is_null() {
                    libc::dlclose(handle);
                    return Err("incomplete IPOPT C interface");
                }
                std::mem::transmute::<Ptr, $ty>(p)
            }
        }};
    }
    Ok(Api {
        create: function!(c"CreateIpoptProblem", Create),
        solve: function!(c"IpoptSolve", Solve),
        free: function!(c"FreeIpoptProblem", Free),
        string: function!(c"AddIpoptStrOption", StrOption),
        integer: function!(c"AddIpoptIntOption", IntOption),
        number: function!(c"AddIpoptNumOption", NumOption),
        intermediate: function!(c"SetIntermediateCallback", Intermediate),
        // SAFETY: all required symbols resolved. The loader retains this handle.
        lapack: unsafe { crate::dense::Lapack::load(handle) },
    })
}
