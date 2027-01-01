//! Small dense subproblems for nonlinear optimality checks. Use only
//! the LP64 LAPACKE symbols of the configured IPOPT library. No search
//! path, link dependency, or fallback to an incompatible integer ABI.
//! Without that library, plane rotations solve the smaller ones.
mod rotations;

use crate::Result;
use std::ffi::c_char;

const ROW_MAJOR: i32 = 101;
const MAX_DIM: usize = 2000;
type Data = *mut f64;
type Gesdd =
    unsafe extern "C" fn(i32, c_char, i32, i32, Data, i32, Data, Data, i32, Data, i32) -> i32;
type Syevd = unsafe extern "C" fn(i32, c_char, c_char, i32, Data, i32, Data) -> i32;
type Gelsd =
    unsafe extern "C" fn(i32, i32, i32, i32, Data, i32, Data, i32, Data, f64, *mut i32) -> i32;

pub(crate) struct Lapack {
    gesdd: Gesdd,
    syevd: Syevd,
    gelsd: Gelsd,
}

#[cfg(any(unix, windows))]
impl Lapack {
    /// SAFETY: the handle must be a live IPOPT library retained for
    /// the lifetime of the program, including its loaded dependencies.
    pub(crate) unsafe fn load(handle: &libloading::Library) -> Option<Self> {
        use std::ffi::CStr;
        type Config = unsafe extern "C" fn() -> *const c_char;
        macro_rules! load {
            ($name:literal,$ty:ty) => {{
                // SAFETY: the caller keeps the handle alive. Each symbol
                // below has its documented C signature. Reject a missing
                // symbol before converting the pointer.
                *unsafe { handle.get::<$ty>($name.to_bytes_with_nul()) }.ok()?
            }};
        }
        let config = load!(c"openblas_get_config", Config);
        // SAFETY: the OpenBLAS configuration string is static and nul-terminated.
        let flags = unsafe { config() };
        if flags.is_null() {
            return None;
        }
        // SAFETY: checked the library-owned string for null above.
        let flags = unsafe { CStr::from_ptr(flags) }.to_str().ok()?;
        if !flags.starts_with("OpenBLAS ") || flags.contains("USE64BITINT") {
            return None;
        }
        Some(Self {
            gesdd: load!(c"LAPACKE_dgesdd", Gesdd),
            syevd: load!(c"LAPACKE_dsyevd", Syevd),
            gelsd: load!(c"LAPACKE_dgelsd", Gelsd),
        })
    }
}

#[cfg(any(unix, windows))]
type Session = crate::ipopt::Session;
#[cfg(not(any(unix, windows)))]
type Session = ();

fn library() -> Result<(&'static Lapack, Session)> {
    #[cfg(any(unix, windows))]
    if let Some(api) = crate::ipopt::lapack()? {
        return Ok(api);
    }
    Err("LP64 LAPACKE unavailable in the configured IPOPT library")
}

pub fn available() -> bool {
    library().is_ok()
}

fn validate(a: &[f64], m: usize, n: usize) -> Result<()> {
    if m == 0 || n == 0 || m > MAX_DIM || n > MAX_DIM || a.len() != m * n {
        return Err("invalid dense matrix dimensions");
    }
    finite(a)
}
fn finite(values: &[f64]) -> Result<()> {
    if values.iter().all(|x| x.is_finite()) {
        Ok(())
    } else {
        Err("non-finite dense matrix")
    }
}

/// All returned vectors occupy contiguous rows, including the complete
/// right null space when the input has more columns than rows.
pub struct Basis {
    pub values: Vec<f64>,
    pub vectors: Vec<f64>,
}

pub fn right_singular(mut matrix: Vec<f64>, m: usize, n: usize) -> Result<Basis> {
    validate(&matrix, m, n)?;
    let (api, _session) = match library() {
        Ok(found) => found,
        Err(why) => return rotations::right_singular(&matrix, m, n).ok_or(why),
    };
    let mut values = vec![0.; m.min(n)];
    let mut u = vec![0.; m * m];
    let mut vectors = vec![0.; n * n];
    let (m, n) = (m as i32, n as i32);
    // SAFETY: all dimensions were checked and fit LP64 lapack_int.
    // Job A writes min(m,n) singular values, square U and square V^T.
    // Row strides equal the column counts of the respective buffers.
    let code = unsafe {
        (api.gesdd)(
            ROW_MAJOR,
            b'A' as c_char,
            m,
            n,
            matrix.as_mut_ptr(),
            n,
            values.as_mut_ptr(),
            u.as_mut_ptr(),
            m,
            vectors.as_mut_ptr(),
            n,
        )
    };
    if code != 0 {
        return Err("singular value decomposition failed");
    }
    finite(&values)?;
    finite(&vectors)?;
    Ok(Basis { values, vectors })
}

/// Eigenvalues in ascending order, with the corresponding eigenvectors.
/// The lower triangular part of the row-major input defines the matrix.
pub fn symmetric(mut matrix: Vec<f64>, n: usize) -> Result<Basis> {
    validate(&matrix, n, n)?;
    let (api, _session) = match library() {
        Ok(found) => found,
        Err(why) => return rotations::symmetric(matrix, n).ok_or(why),
    };
    let mut values = vec![0.; n];
    // SAFETY: the checked n by n array is overwritten by the orthonormal
    // columns and the separate n-element output holds the eigenvalues.
    let code = unsafe {
        (api.syevd)(
            ROW_MAJOR,
            b'V' as c_char,
            b'L' as c_char,
            n as i32,
            matrix.as_mut_ptr(),
            n as i32,
            values.as_mut_ptr(),
        )
    };
    if code != 0 {
        return Err("symmetric eigendecomposition failed");
    }
    finite(&values)?;
    finite(&matrix)?;
    for i in 0..n {
        for j in 0..i {
            matrix.swap(i * n + j, j * n + i);
        }
    }
    Ok(Basis {
        values,
        vectors: matrix,
    })
}

/// Precomputed Moore-Penrose pseudoinverse `P = V * S^+ * U^T` (row-major `n × m`)
/// for repeated chord-Newton least-squares solves against the same base Jacobian.
pub struct PseudoInverse {
    m: usize,
    n: usize,
    data: Vec<f64>,
}

impl PseudoInverse {
    pub fn new(mut matrix: Vec<f64>, m: usize, n: usize, rcond: f64) -> Result<Self> {
        validate(&matrix, m, n)?;
        let (api, _session) = library()?;
        let r = m.min(n);
        let mut values = vec![0.; r];
        let mut u = vec![0.; m * m];
        let mut vt = vec![0.; n * n];
        let (mi, ni) = (m as i32, n as i32);
        // SAFETY: all dimensions were validated and fit LP64 lapack_int.
        let code = unsafe {
            (api.gesdd)(
                ROW_MAJOR,
                b'A' as c_char,
                mi,
                ni,
                matrix.as_mut_ptr(),
                ni,
                values.as_mut_ptr(),
                u.as_mut_ptr(),
                mi,
                vt.as_mut_ptr(),
                ni,
            )
        };
        if code != 0 {
            return Err("singular value decomposition failed");
        }
        finite(&values)?;
        finite(&u)?;
        finite(&vt)?;
        let cutoff = values.first().copied().unwrap_or(0.) * rcond;
        let mut data = vec![0.; n * m];
        for (k, &s) in values.iter().enumerate() {
            if s <= cutoff {
                break;
            }
            let inv = 1. / s;
            let v_row = &vt[k * n..(k + 1) * n];
            for j in 0..n {
                let vj = v_row[j] * inv;
                if vj == 0. {
                    continue;
                }
                let out_row = &mut data[j * m..(j + 1) * m];
                for i in 0..m {
                    out_row[i] += vj * u[i * m + k];
                }
            }
        }
        finite(&data)?;
        Ok(Self { m, n, data })
    }

    pub fn apply(&self, rhs: &[f64]) -> Vec<f64> {
        debug_assert_eq!(rhs.len(), self.m);
        let mut out = vec![0.; self.n];
        for (j, dst) in out.iter_mut().enumerate() {
            let row = &self.data[j * self.m..(j + 1) * self.m];
            let mut sum = 0.;
            for (&a, &b) in row.iter().zip(rhs) {
                sum += a * b;
            }
            *dst = sum;
        }
        out
    }
}

/// Return the minimum-norm correction, using the same relative singular
/// value cutoff as the reference's float64 least-squares solve.
pub fn least_squares(matrix: Vec<f64>, rhs: Vec<f64>, n: usize) -> Result<Vec<f64>> {
    let rcond = f64::EPSILON * rhs.len().max(n) as f64;
    least_squares_within(matrix, rhs, n, rcond)
}

/// The same with a cutoff of the caller, so that directions in which the
/// matrix is almost singular take no part in the correction.
pub fn least_squares_within(
    mut matrix: Vec<f64>,
    mut rhs: Vec<f64>,
    n: usize,
    rcond: f64,
) -> Result<Vec<f64>> {
    let m = rhs.len();
    validate(&matrix, m, n)?;
    finite(&rhs)?;
    let (api, _session) = match library() {
        Ok(found) => found,
        Err(why) => return rotations::least_squares(&matrix, &rhs, n, rcond).ok_or(why),
    };
    let mut values = vec![0.; m.min(n)];
    let mut rank = 0;
    rhs.resize(m.max(n), 0.);
    // SAFETY: one right-hand side in a max(m,n) by 1 buffer, with
    // row stride one. The other disjoint buffers have checked sizes.
    let code = unsafe {
        (api.gelsd)(
            ROW_MAJOR,
            m as i32,
            n as i32,
            1,
            matrix.as_mut_ptr(),
            n as i32,
            rhs.as_mut_ptr(),
            1,
            values.as_mut_ptr(),
            rcond,
            &mut rank,
        )
    };
    if code != 0 {
        return Err("least-squares projection failed");
    }
    rhs.truncate(n);
    finite(&rhs)?;
    Ok(rhs)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn dimensions_and_nonfinite_values_are_checked_before_loading() {
        assert!(right_singular(vec![], usize::MAX, usize::MAX).is_err());
        assert!(symmetric(vec![1.; 3], 2).is_err());
        assert!(least_squares(vec![1.], vec![f64::NAN], 1).is_err());
        assert!(validate(&[f64::INFINITY], 1, 1).is_err());
        assert!(validate(&[], 0, 0).is_err());
    }
    #[test]
    fn rectangular_null_space_and_rank_deficient_restoration() {
        let a = vec![1., 2., 0., 0., 1., 1.];
        let basis = right_singular(a, 2, 3).unwrap();
        assert_eq!(basis.values.len(), 2);
        let v = &basis.vectors[6..];
        assert!((v[0] + 2. * v[1]).abs() < 1e-14);
        assert!((v[1] + v[2]).abs() < 1e-14);
        let x = least_squares(vec![1., 1., 2., 2.], vec![2., 4.], 2).unwrap();
        assert!(x.iter().all(|v| (v - 1.).abs() < 1e-14));
        let x = least_squares(vec![1., 0., 1.], vec![6.], 3).unwrap();
        assert!((x[0] - 3.).abs() < 1e-14 && x[1].abs() < 1e-14 && (x[2] - 3.).abs() < 1e-14);
        let b = symmetric(vec![2., 1., 1., 2.], 2).unwrap();
        assert!((b.values[0] - 1.).abs() < 1e-14 && (b.values[1] - 3.).abs() < 1e-14);
        assert!((b.vectors[0] + b.vectors[1]).abs() < 1e-14);
        assert!((b.vectors[2] - b.vectors[3]).abs() < 1e-14);
    }
}
