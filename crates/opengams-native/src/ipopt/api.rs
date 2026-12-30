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
/// The same function if the library uses 64-bit indices.
type WideCreate = unsafe extern "C" fn(
    i64,
    *const f64,
    *const f64,
    i64,
    *const f64,
    *const f64,
    i64,
    i64,
    i64,
    Objective,
    Rows,
    Objective,
    Jacobian,
    Hessian,
) -> Ptr;
type Version = unsafe extern "C" fn(*mut i32, *mut i32, *mut i32);
type Solve = unsafe extern "C" fn(Ptr, Real, Real, Real, Real, Real, Real, Ptr) -> i32;
type Free = unsafe extern "C" fn(Ptr);
type StrOption = unsafe extern "C" fn(Ptr, *const c_char, *const c_char) -> bool;
type IntOption = unsafe extern "C" fn(Ptr, *const c_char, i32) -> bool;
type NumOption = unsafe extern "C" fn(Ptr, *const c_char, f64) -> bool;
type Intermediate = unsafe extern "C" fn(Ptr, Progress) -> bool;

pub(super) struct Api {
    pub lapack: Option<crate::dense::Lapack>,
    pub runtimes: super::threads::Runtimes,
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

/// These callbacks are only passed to the index probe, which never
/// starts a solve.
mod unused {
    use super::{Index, Ptr, Real};
    pub unsafe extern "C" fn objective(_: i32, _: Real, _: bool, _: Real, _: Ptr) -> bool {
        false
    }
    pub unsafe extern "C" fn rows(_: i32, _: Real, _: bool, _: i32, _: Real, _: Ptr) -> bool {
        false
    }
    pub unsafe extern "C" fn jacobian(
        _: i32,
        _: Real,
        _: bool,
        _: i32,
        _: i32,
        _: Index,
        _: Index,
        _: Real,
        _: Ptr,
    ) -> bool {
        false
    }
    pub unsafe extern "C" fn hessian(
        _: i32,
        _: Real,
        _: bool,
        _: f64,
        _: i32,
        _: Real,
        _: bool,
        _: i32,
        _: Index,
        _: Index,
        _: Real,
        _: Ptr,
    ) -> bool {
        false
    }
}

/// A 64-bit build has the same symbols. Ask for -2^32 rows: a library
/// with 32-bit indices reads zero rows and creates the empty problem,
/// one with 64-bit indices refuses the negative number.
fn narrow_indices(create: WideCreate, free: Free) -> bool {
    let bound = 0.;
    // SAFETY: both bounds point to the single column. No row or matrix
    // entry is declared, so the null row bounds are never read. Integer
    // arguments occupy full registers or slots in the supported ABIs.
    unsafe {
        let handle = create(
            1,
            &bound,
            &bound,
            -(1 << 32),
            std::ptr::null(),
            std::ptr::null(),
            0,
            0,
            0,
            unused::objective,
            unused::rows,
            unused::objective,
            unused::jacobian,
            unused::hessian,
        );
        if handle.is_null() {
            return false;
        }
        free(handle);
    }
    true
}

fn load() -> Result<Api> {
    let file = std::env::var_os("OPENGAMS_IPOPT_LIB")
        .ok_or("IPOPT unavailable: set OPENGAMS_IPOPT_LIB")?;
    if !std::path::Path::new(&file).is_absolute() {
        return Err("IPOPT unavailable: OPENGAMS_IPOPT_LIB must be an absolute path");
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
        ($name:literal,$ty:ty,$missing:expr) => {{
            // SAFETY: the names and corresponding function signatures are
            // those of the standard IPOPT C API. Check dlsym before casting.
            unsafe {
                let p = libc::dlsym(handle, $name.as_ptr());
                if p.is_null() {
                    libc::dlclose(handle);
                    return Err($missing);
                }
                std::mem::transmute::<Ptr, $ty>(p)
            }
        }};
        ($name:literal,$ty:ty) => {
            function!($name, $ty, "incomplete IPOPT C interface")
        };
    }
    // Before 3.14 the callbacks used a four-byte truth value.
    const OLD: &str =
        "IPOPT unavailable: OPENGAMS_IPOPT_LIB must be IPOPT 3.14 or a later 3.x version";
    let version = function!(c"GetIpoptVersion", Version, OLD);
    let (mut major, mut minor, mut release) = (0, 0, 0);
    // SAFETY: the function writes three C integers.
    unsafe { version(&mut major, &mut minor, &mut release) };
    let free = function!(c"FreeIpoptProblem", Free);
    let supported = if major != 3 || minor < 14 {
        Err(OLD)
    } else if !narrow_indices(function!(c"CreateIpoptProblem", WideCreate), free) {
        Err("IPOPT unavailable: OPENGAMS_IPOPT_LIB uses 64-bit instead of 32-bit indices")
    } else {
        Ok(())
    };
    if let Err(why) = supported {
        // SAFETY: no function pointer of this library is kept.
        unsafe { libc::dlclose(handle) };
        return Err(why);
    }
    Ok(Api {
        create: function!(c"CreateIpoptProblem", Create),
        solve: function!(c"IpoptSolve", Solve),
        free,
        string: function!(c"AddIpoptStrOption", StrOption),
        integer: function!(c"AddIpoptIntOption", IntOption),
        number: function!(c"AddIpoptNumOption", NumOption),
        intermediate: function!(c"SetIntermediateCallback", Intermediate),
        // SAFETY: all required symbols resolved. The loader retains this handle.
        lapack: unsafe { crate::dense::Lapack::load(handle) },
        // SAFETY: as above.
        runtimes: unsafe { super::threads::Runtimes::load(handle) },
    })
}
