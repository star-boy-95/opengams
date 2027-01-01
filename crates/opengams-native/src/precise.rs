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
type Init = unsafe extern "C" fn(*mut Raw, c_long);
type Clear = unsafe extern "C" fn(*mut Raw);
type Get = unsafe extern "C" fn(*const Raw, c_int) -> f64;
type Set = unsafe extern "C" fn(*mut Raw, f64, c_int) -> c_int;
type Pred = unsafe extern "C" fn(*const Raw) -> c_int;

struct Api {
    #[cfg(any(unix, windows))]
    _library: libloading::Library,
    init: Init,
    clear: Clear,
    get: Get,
    set: Set,
    free_cache: unsafe extern "C" fn(),
    read_decimal: SetStr,
    write_decimal: GetStr,
    number: Pred,
    integer: Pred,
    cmp: unsafe extern "C" fn(*const Raw, *const Raw) -> c_int,
    copy: UnaryFn,
    next_above: unsafe extern "C" fn(*mut Raw),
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
    #[cfg(windows)]
    // SAFETY: configured by the host before the first MPFR operation.
    let handle = unsafe { crate::library::open(BUNDLED.get()?) }?;
    #[cfg(unix)]
    let handle = if let Some(path) = BUNDLED.get() {
        // SAFETY: as above.
        unsafe { crate::library::open(path) }?
    } else {
        #[cfg(target_os = "linux")]
        let library = "libmpfr.so.6";
        #[cfg(target_os = "macos")]
        let library = "/opt/homebrew/opt/mpfr/lib/libmpfr.6.dylib";
        // SAFETY: fixed system library for standalone engine builds.
        unsafe { libloading::Library::new(library) }.ok()?
    };
    macro_rules! function {
        ($name:expr, $ty:ty) => {{
            // SAFETY: fixed MPFR C signatures. Api retains the handle.
            *unsafe { handle.get::<$ty>($name.to_bytes_with_nul()) }.ok()?
        }};
    }
    let version = function!(c"mpfr_get_version", unsafe extern "C" fn() -> *const c_char);
    let threads = function!(c"mpfr_buildopt_tls_p", unsafe extern "C" fn() -> c_int);
    let precision = function!(c"mpfr_get_prec", unsafe extern "C" fn(*const Raw) -> c_long);
    let init = function!(c"mpfr_init2", Init);
    let clear = function!(c"mpfr_clear", Clear);
    let set = function!(c"mpfr_set_d", Set);
    // SAFETY: the version is a static string. The number is written only
    // through the library and compared with the layout assumed above. The
    // spare words keep a larger object within the same allocation.
    let supported = unsafe {
        let text = version();
        let mut raw = [const { MaybeUninit::<Raw>::zeroed() }; 2];
        let number = raw.as_mut_ptr().cast::<Raw>();
        init(number, 64);
        set(number, -6., 0);
        let layout = (*number).precision == 64
            && precision(number) == 64
            && (*number).sign == -1
            && (*number).exponent == 3
            && !(*number).limbs.is_null()
            && *(*number).limbs == 3 << 62;
        clear(number);
        // Worker threads evaluate at the same time, each with flags and
        // caches of its own.
        layout
            && !text.is_null()
            && std::ffi::CStr::from_ptr(text).to_bytes().starts_with(b"4.")
            && threads() != 0
    };
    if !supported {
        return None; // Closes the library. No pointer into it is kept.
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
        init,
        clear,
        set,
        get: function!(c"mpfr_get_d", Get),
        free_cache: function!(c"mpfr_free_cache", unsafe extern "C" fn()),
        read_decimal: function!(c"mpfr_set_str", SetStr),
        write_decimal: function!(c"mpfr_get_str", GetStr),
        number: function!(c"mpfr_number_p", Pred),
        integer: function!(c"mpfr_integer_p", Pred),
        cmp: function!(
            c"mpfr_cmp",
            unsafe extern "C" fn(*const Raw, *const Raw) -> c_int
        ),
        copy: function!(c"mpfr_set", UnaryFn),
        next_above: function!(c"mpfr_nextabove", unsafe extern "C" fn(*mut Raw)),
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

/// MPFR keeps constants such as log(2) for each thread until asked to
/// release them. Reuse 448-bit limb allocations on the same thread to avoid
/// repeated mpfr_init2/mpfr_clear heap churn during row verification.
const POOLED_BITS: c_long = 448;
const POOL_LIMIT: usize = 256;

struct Pool {
    api: &'static Api,
    free: Vec<Raw>,
}
impl Drop for Pool {
    fn drop(&mut self) {
        for mut raw in self.free.drain(..) {
            // SAFETY: every pooled Raw was initialized with this api and is uniquely owned.
            unsafe { (self.api.clear)(&mut raw) }
        }
        // SAFETY: the library stays loaded. Later calls refill the cache.
        unsafe { (self.api.free_cache)() }
    }
}
thread_local! {
    static POOL: std::cell::RefCell<Option<Pool>> = const { std::cell::RefCell::new(None) };
}

pub struct Real {
    value: Raw,
    api: &'static Api,
}

impl Drop for Real {
    fn drop(&mut self) {
        if self.value.precision == POOLED_BITS
            && POOL
                .try_with(|cell| {
                    let Ok(mut slot) = cell.try_borrow_mut() else {
                        return false;
                    };
                    if let Some(pool) = slot.as_mut()
                        && pool.free.len() < POOL_LIMIT
                    {
                        pool.free.push(Raw { ..self.value });
                        return true;
                    }
                    false
                })
                .unwrap_or(false)
        {
            return;
        }
        // SAFETY: only init constructs Real. It uniquely owns the limbs.
        unsafe { (self.api.clear)(&mut self.value) }
    }
}

impl Real {
    fn init(api: &'static Api, precision: c_long) -> Self {
        let reused = POOL
            .try_with(|cell| {
                let Ok(mut slot) = cell.try_borrow_mut() else {
                    return None;
                };
                let pool = slot.get_or_insert_with(|| Pool {
                    api,
                    free: Vec::with_capacity(64),
                });
                if precision == POOLED_BITS {
                    pool.free.pop()
                } else {
                    None
                }
            })
            .ok()
            .flatten();
        if let Some(value) = reused {
            return Self { value, api };
        }
        let mut raw = MaybeUninit::uninit();
        // SAFETY: raw has the correct size and alignment. The precision
        // was checked in new. init2 initializes the object, including its
        // limb allocation, and the destructor clears or pools it exactly once.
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
    fn apply_unary(&self, op: Unary, direction: Direction) -> (Self, c_int) {
        let mut out = Self::init(self.api, self.value.precision);
        // SAFETY: operands are initialized, with a distinct exclusive output.
        let inexact = unsafe {
            (self.api.unary[op as usize])(&mut out.value, &self.value, direction as c_int)
        };
        (out, inexact)
    }
    fn apply_binary(&self, op: Binary, rhs: &Self, direction: Direction) -> (Self, c_int) {
        let mut out = Self::init(self.api, self.value.precision);
        // SAFETY: initialized input references are read-only and can alias one
        // another. Only the newly allocated result is writable.
        let inexact = unsafe {
            (self.api.binary[op as usize])(
                &mut out.value,
                &self.value,
                &rhs.value,
                direction as c_int,
            )
        };
        (out, inexact)
    }
    /// Every operation rounds correctly and reports whether it was exact.
    /// An inexact value lies strictly between the result rounded down and
    /// the next number, which is therefore the result rounded up.
    fn both((lo, inexact): (Self, c_int)) -> Option<[Self; 2]> {
        let lo = lo.finite()?;
        let mut hi = Self::init(lo.api, lo.value.precision);
        // SAFETY: both values are initialized and hi is exclusively owned.
        // The precisions agree, so the copy is exact.
        unsafe {
            (lo.api.copy)(&mut hi.value, &lo.value, 0);
            if inexact != 0 {
                (lo.api.next_above)(&mut hi.value);
            }
        }
        Some([lo, hi.finite()?])
    }
    /// Return `(lo, None)` when the operation is exact, avoiding a second
    /// allocation and copy, or `(lo, Some(hi))` when inexact.
    fn exact_or_pair((lo, inexact): (Self, c_int)) -> Option<(Self, Option<Self>)> {
        let lo = lo.finite()?;
        if inexact == 0 {
            return Some((lo, None));
        }
        let mut hi = Self::init(lo.api, lo.value.precision);
        // SAFETY: both values are initialized and hi is exclusively owned.
        // The precisions agree, so the copy is exact.
        unsafe {
            (lo.api.copy)(&mut hi.value, &lo.value, 0);
            (lo.api.next_above)(&mut hi.value);
        }
        Some((lo, Some(hi.finite()?)))
    }
    pub fn duplicate(&self) -> Self {
        let mut out = Self::init(self.api, self.value.precision);
        // SAFETY: both values are initialized with identical precision.
        unsafe {
            (self.api.copy)(&mut out.value, &self.value, 0);
        }
        out
    }
    pub fn unary(&self, op: Unary, direction: Direction) -> Option<Self> {
        self.apply_unary(op, direction).0.finite()
    }
    pub fn binary(&self, op: Binary, rhs: &Self, direction: Direction) -> Option<Self> {
        self.apply_binary(op, rhs, direction).0.finite()
    }
    /// The results rounded down and up, for the cost of one evaluation.
    pub fn unary_bounds(&self, op: Unary) -> Option<[Self; 2]> {
        Self::both(self.apply_unary(op, Direction::Down))
    }
    /// Exact point or outward pair for one unary evaluation.
    pub fn unary_exact(&self, op: Unary) -> Option<(Self, Option<Self>)> {
        Self::exact_or_pair(self.apply_unary(op, Direction::Down))
    }
    /// The results rounded down and up. An exact zero has the sign of
    /// the first, which can differ from rounding a sum or difference up.
    pub fn binary_bounds(&self, op: Binary, rhs: &Self) -> Option<[Self; 2]> {
        Self::both(self.apply_binary(op, rhs, Direction::Down))
    }
    /// Exact point or outward pair for one binary evaluation.
    pub fn binary_exact(&self, op: Binary, rhs: &Self) -> Option<(Self, Option<Self>)> {
        Self::exact_or_pair(self.apply_binary(op, rhs, Direction::Down))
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
    let read = |direction: Direction| {
        let mut a = Real::new(0., 1024)?;
        // SAFETY: CString supplies a live, terminated input. The output
        // belongs exclusively to a and is initialized for this precision.
        let status =
            unsafe { (a.api.read_decimal)(&mut a.value, input.as_ptr(), 10, direction as c_int) };
        if status != 0 { None } else { a.finite() }
    };
    let write = |y: &Real| {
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
        // C long has 32 bits on Windows and 64 elsewhere.
        #[allow(clippy::useless_conversion)]
        Some((
            mantissa,
            i32::try_from(exponent).ok()?.checked_sub(digits as i32)?,
        ))
    };
    let (a, b) = (read(Direction::Down)?, read(Direction::Up)?);
    let [lo, hi] = if a.compare(&b).is_eq() {
        a.unary_bounds(operation)?
    } else {
        [
            a.unary(operation, Direction::Down)?,
            b.unary(operation, Direction::Up)?,
        ]
    };
    let rounded = write(&lo)?;
    (rounded == write(&hi)?).then_some(rounded)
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
    fn paired_bounds_equal_two_directed_evaluations() {
        if !available() {
            return;
        }
        // Exact and inexact results of either sign, powers of two, and
        // results outside the domain or the range of finite numbers.
        let inputs = [
            0., -0., 1., -1., 2., -2., 0.5, 3., -3., 0.1, -0.7, 1e-300, 1e300, 709.5, -745.,
        ];
        let same = |pair: Option<[Real; 2]>, lo: Option<Real>, hi: Option<Real>| {
            let bits = |x: &Real, y: &Real| x.compare(y).is_eq();
            match (pair, lo.zip(hi)) {
                (Some([a, b]), Some((c, d))) => bits(&a, &c) && bits(&b, &d),
                (None, None) => true,
                _ => false,
            }
        };
        for x in inputs.map(|x| Real::new(x, 160).unwrap()) {
            use Unary::*;
            for op in [
                Neg, Abs, Sqrt, Exp, Log, Log10, Log2, Sin, Cos, Tan, Asin, Acos, Atan, Sinh, Cosh,
                Tanh, Floor, Ceil, Round, Trunc, Erf, Erfc, Gamma, LogGamma, Digamma,
            ] {
                assert!(
                    same(x.unary_bounds(op), x.unary(op, Down), x.unary(op, Up)),
                    "{} {}",
                    op as usize,
                    x.double(Down)
                );
            }
            for y in inputs.map(|y| Real::new(y, 160).unwrap()) {
                use Binary::*;
                for op in [Add, Sub, Mul, Div, Atan2, Pow, Min, Max] {
                    assert!(
                        same(
                            x.binary_bounds(op, &y),
                            x.binary(op, &y, Down),
                            x.binary(op, &y, Up)
                        ),
                        "{} {} {}",
                        op as usize,
                        x.double(Down),
                        y.double(Down)
                    );
                }
            }
        }
    }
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
