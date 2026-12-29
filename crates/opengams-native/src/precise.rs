//! Finite numbers with explicit directed rounding. No global precision,
//! exponent limits or rounding mode are changed. System MPFR is optional.
//!
//! The C ABI below is the 64-bit GMP limb build of MPFR 4 (LP64 or LLP64),
//! with both mpfr_prec_t and mpfr_exp_t configured as signed long.
use std::cmp::Ordering;
use std::ffi::{CString, c_char, c_int, c_long};
use std::mem::MaybeUninit;
use std::sync::OnceLock;

#[repr(C)]
struct Raw {
    precision: c_long,
    sign: c_int,
    exponent: c_long,
    limbs: *mut u64,
}

#[derive(Clone, Copy)]
#[repr(i32)]
pub enum Direction {
    Up = 2,
    Down = 3,
}

type UnaryFn = unsafe extern "C" fn(*mut Raw, *const Raw, c_int) -> c_int;
type BinaryFn = unsafe extern "C" fn(*mut Raw, *const Raw, *const Raw, c_int) -> c_int;
type SetStr = unsafe extern "C" fn(*mut Raw, *const c_char, c_int, c_int) -> c_int;
type GetStr =
    unsafe extern "C" fn(*mut c_char, *mut c_long, c_int, usize, *const Raw, c_int) -> *mut c_char;
type Pred = unsafe extern "C" fn(*const Raw) -> c_int;

struct Api {
    #[cfg(any(unix, windows))]
    _library: libloading::Library,
    init: unsafe extern "C" fn(*mut Raw, c_long),
    clear: unsafe extern "C" fn(*mut Raw),
    get: unsafe extern "C" fn(*const Raw, c_int) -> f64,
    set: unsafe extern "C" fn(*mut Raw, f64, c_int) -> c_int,
    read_decimal: SetStr,
    write_decimal: GetStr,
    number: Pred,
    integer: Pred,
    cmp: unsafe extern "C" fn(*const Raw, *const Raw) -> c_int,
    unary: [UnaryFn; Unary::COUNT],
    binary: [BinaryFn; Binary::COUNT],
}

macro_rules! operators {
    ($name:ident, $($op:ident => $symbol:literal),+ $(,)?) => {
        #[derive(Clone, Copy, PartialEq, Eq)]
        pub enum $name { $($op),+ }
        impl $name {
            const COUNT: usize = [$(Self::$op),+].len();
            #[cfg(all(any(target_os="linux",target_os="macos",windows),target_pointer_width="64"))]
            const NAMES: [&'static std::ffi::CStr; Self::COUNT] = [$($symbol),+];
        }
    };
}
operators!(Unary,
    Neg => c"mpfr_neg", Abs => c"mpfr_abs", Sqrt => c"mpfr_sqrt",
    Exp => c"mpfr_exp", Log => c"mpfr_log", Log10 => c"mpfr_log10", Log2 => c"mpfr_log2",
    Sin => c"mpfr_sin", Cos => c"mpfr_cos", Tan => c"mpfr_tan",
    Asin => c"mpfr_asin", Acos => c"mpfr_acos", Atan => c"mpfr_atan",
    Sinh => c"mpfr_sinh", Cosh => c"mpfr_cosh", Tanh => c"mpfr_tanh",
    Floor => c"mpfr_rint_floor", Ceil => c"mpfr_rint_ceil",
    Round => c"mpfr_rint_round", Trunc => c"mpfr_rint_trunc",
    Erf => c"mpfr_erf", Erfc => c"mpfr_erfc",
    Gamma => c"mpfr_gamma", LogGamma => c"mpfr_lngamma", Digamma => c"mpfr_digamma",
);
operators!(Binary,
    Add => c"mpfr_add", Sub => c"mpfr_sub", Mul => c"mpfr_mul", Div => c"mpfr_div",
    Atan2 => c"mpfr_atan2", Pow => c"mpfr_pow", Min => c"mpfr_min", Max => c"mpfr_max",
);

#[cfg(not(all(
    any(target_os = "linux", target_os = "macos", windows),
    target_pointer_width = "64"
)))]
fn load() -> Option<Api> {
    None
}

#[cfg(all(
    any(target_os = "linux", target_os = "macos", windows),
    target_pointer_width = "64"
))]
fn load() -> Option<Api> {
    let handle = if let Some(path) = BUNDLED.get() {
        // SAFETY: configured by the host before the first MPFR operation.
        unsafe { crate::library::open(path) }?
    } else {
        #[cfg(target_os = "linux")]
        let library = "libmpfr.so.6";
        #[cfg(target_os = "macos")]
        let library = "/opt/homebrew/opt/mpfr/lib/libmpfr.6.dylib";
        #[cfg(windows)]
        return None;
        #[cfg(unix)]
        // SAFETY: fixed system library for standalone engine builds.
        unsafe { libloading::Library::new(library) }.ok()?
    };
    macro_rules! function {
        ($name:expr, $ty:ty) => {{
            // SAFETY: fixed MPFR C signatures. Api retains the handle.
            *unsafe { handle.get::<$ty>($name.to_bytes_with_nul()) }.ok()?
        }};
    }
    let mut unary = [function!(Unary::NAMES[0], UnaryFn); Unary::COUNT];
    let mut binary = [function!(Binary::NAMES[0], BinaryFn); Binary::COUNT];
    for (f, name) in unary.iter_mut().zip(Unary::NAMES) {
        *f = function!(name, UnaryFn);
    }
    for (f, name) in binary.iter_mut().zip(Binary::NAMES) {
        *f = function!(name, BinaryFn);
    }
    Some(Api {
        init: function!(c"mpfr_init2", unsafe extern "C" fn(*mut Raw, c_long)),
        clear: function!(c"mpfr_clear", unsafe extern "C" fn(*mut Raw)),
        set: function!(
            c"mpfr_set_d",
            unsafe extern "C" fn(*mut Raw, f64, c_int) -> c_int
        ),
        get: function!(
            c"mpfr_get_d",
            unsafe extern "C" fn(*const Raw, c_int) -> f64
        ),
        read_decimal: function!(c"mpfr_set_str", SetStr),
        write_decimal: function!(c"mpfr_get_str", GetStr),
        number: function!(c"mpfr_number_p", Pred),
        integer: function!(c"mpfr_integer_p", Pred),
        cmp: function!(
            c"mpfr_cmp",
            unsafe extern "C" fn(*const Raw, *const Raw) -> c_int
        ),
        unary,
        binary,
        _library: handle,
    })
}

static BUNDLED: OnceLock<std::path::PathBuf> = OnceLock::new();

/// Select a specific MPFR library before first use. Never substitute a
/// system copy if the requested library cannot be loaded.
///
/// # Safety
/// The host must provide a trusted MPFR 4 library with the ABI above.
pub unsafe fn configure(path: &std::path::Path) -> bool {
    BUNDLED.get_or_init(|| path.to_owned()) == path && available()
}

static LIBRARY: OnceLock<Option<Api>> = OnceLock::new();
pub fn available() -> bool {
    LIBRARY.get_or_init(load).is_some()
}

pub struct Real {
    value: Raw,
    api: &'static Api,
}

impl Drop for Real {
    fn drop(&mut self) {
        // SAFETY: only init constructs Real. It uniquely owns the limbs.
        unsafe { (self.api.clear)(&mut self.value) }
    }
}

impl Real {
    fn init(api: &'static Api, precision: c_long) -> Self {
        let mut raw = MaybeUninit::uninit();
        // SAFETY: raw has the correct size and alignment. The precision
        // was checked in new. init2 initializes the object, including its
        // limb allocation, and the destructor calls clear exactly once.
        unsafe {
            (api.init)(raw.as_mut_ptr(), precision);
            Self {
                value: raw.assume_init(),
                api,
            }
        }
    }
    /// Input doubles are exact, including subnormal values.
    pub fn new(input: f64, bits: u16) -> Option<Self> {
        if !(53..=4096).contains(&bits) || !input.is_finite() {
            return None;
        }
        let mut out = Self::init(LIBRARY.get_or_init(load).as_ref()?, bits.into());
        // SAFETY: out is initialized and exclusively borrowed for the write.
        let inexact = unsafe { (out.api.set)(&mut out.value, input, 0) };
        (inexact == 0).then_some(out)
    }
    fn finite(self) -> Option<Self> {
        // SAFETY: the initialized value stays alive for the call.
        let finite = unsafe { (self.api.number)(&self.value) };
        (finite != 0).then_some(self)
    }
    pub fn is_integer(&self) -> bool {
        // SAFETY: the input is initialized and read-only.
        unsafe { (self.api.integer)(&self.value) != 0 }
    }
    pub fn compare(&self, rhs: &Self) -> Ordering {
        // SAFETY: both inputs are initialized, finite and read-only.
        unsafe { (self.api.cmp)(&self.value, &rhs.value).cmp(&0) }
    }
    pub fn double(&self, direction: Direction) -> f64 {
        // SAFETY: self is live. Both enum values denote MPFR rounding modes.
        unsafe { (self.api.get)(&self.value, direction as c_int) }
    }
    pub fn unary(&self, op: Unary, direction: Direction) -> Option<Self> {
        let mut out = Self::init(self.api, self.value.precision);
        // SAFETY: operands are initialized, with a distinct exclusive output.
        unsafe {
            (self.api.unary[op as usize])(&mut out.value, &self.value, direction as c_int);
        }
        out.finite()
    }
    pub fn binary(&self, op: Binary, rhs: &Self, direction: Direction) -> Option<Self> {
        let mut out = Self::init(self.api, self.value.precision);
        // SAFETY: initialized input references are read-only and can alias one
        // another. Only the newly allocated result is writable.
        unsafe {
            (self.api.binary[op as usize])(
                &mut out.value,
                &self.value,
                &rhs.value,
                direction as c_int,
            );
        }
        out.finite()
    }
}

/// Evaluate a monotone elementary function of a finite decimal, rounded
/// to the nearest decimal with the given number of significant figures.
/// Return no result unless both directed evaluations round identically.
/// The value of the returned pair is integer(digits) * 10^exponent.
pub fn decimal_function(input: &str, operation: Unary, digits: usize) -> Option<(String, i32)> {
    if !matches!(operation, Unary::Exp | Unary::Log | Unary::Sqrt)
        || !(2..=128).contains(&digits)
        || input.len() > 2048
    {
        return None;
    }
    let input = CString::new(input).ok()?;
    let eval = |direction: Direction| {
        let mut a = Real::new(0., 1024)?;
        // SAFETY: CString supplies a live, terminated input. The output
        // belongs exclusively to a and is initialized for this precision.
        if unsafe { (a.api.read_decimal)(&mut a.value, input.as_ptr(), 10, direction as c_int) }
            != 0
        {
            return None;
        }
        let y = a.finite()?.unary(operation, direction)?;
        let mut exponent = 0;
        // mpfr_get_str needs space for n digits, a sign and a trailing
        // NUL. The rounding constant zero is nearest, with ties to even.
        let mut buf = [0u8; 130];
        // SAFETY: digits is bounded by 128, the argument is finite, and
        // the two disjoint output buffers are valid throughout the call.
        let result = unsafe {
            (y.api.write_decimal)(
                buf.as_mut_ptr().cast(),
                &mut exponent,
                10,
                digits,
                &y.value,
                0,
            )
        };
        if result.is_null() {
            return None;
        }
        let end = buf.iter().position(|&b| b == 0)?;
        let mantissa = std::str::from_utf8(&buf[..end]).ok()?.to_owned();
        Some((
            mantissa,
            i32::try_from(exponent).ok()?.checked_sub(digits as i32)?,
        ))
    };
    let rounded = eval(Direction::Down)?;
    (rounded == eval(Direction::Up)?).then_some(rounded)
}

#[cfg(test)]
mod tests {
    #[test]
    fn decimal_precision_requires_agreement_of_both_bounds() {
        use super::{Unary, decimal_function};
        if !super::available() {
            return;
        }
        assert_eq!(
            decimal_function("2", Unary::Sqrt, 10),
            Some(("1414213562".into(), -9))
        );
        assert_eq!(
            decimal_function("0.5", Unary::Log, 8),
            Some(("-69314718".into(), -8))
        );
        assert_eq!(decimal_function("-1", Unary::Sqrt, 40), None);
        assert_eq!(decimal_function("0", Unary::Exp, 129), None);
        assert_eq!(decimal_function("1", Unary::Sin, 40), None);
    }

    use super::*;
    use Direction::*;
    #[test]
    fn exact_inputs_and_outward_endpoints() {
        assert!(Real::new(1.0, 52).is_none());
        assert!(Real::new(f64::NAN, 160).is_none());
        if !available() {
            return;
        }
        let n = |x| Real::new(x, 160).unwrap();
        let tiny = n(f64::from_bits(1));
        assert_eq!(tiny.double(Down).to_bits(), 1);
        let one = n(1.);
        let three = n(3.);
        let lo = one.binary(Binary::Div, &three, Down).unwrap();
        let hi = one.binary(Binary::Div, &three, Up).unwrap();
        assert_eq!(lo.compare(&hi), Ordering::Less);
        assert_eq!(lo.double(Down), 1. / 3.);
        assert_eq!(hi.double(Up), (1f64 / 3.).next_up());
        assert!(one.binary(Binary::Div, &n(0.), Up).is_none());
        assert!(n(-1.).unary(Unary::Log, Down).is_none());
        let lost = n(1e30)
            .binary(Binary::Add, &one, Down)
            .unwrap()
            .binary(Binary::Sub, &n(1e30), Down)
            .unwrap();
        assert!(lost.is_integer());
        assert_eq!(lost.double(Down), 1.);
        assert_eq!(
            n(2.).unary(Unary::Sqrt, Up).unwrap().double(Up),
            2f64.sqrt()
        );
        assert_eq!(n(-1.5).unary(Unary::Round, Up).unwrap().double(Up), -2.);
    }
}
