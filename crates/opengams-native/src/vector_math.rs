//! Optional high-accuracy vector operations used by the reference's float64
//! arrays on AVX-512. Only the solver tape uses this rounding convention.
//! Source arithmetic keeps the ordinary scalar implementation.

#[cfg(has_svml)]
unsafe extern "C" {
    fn opengams_exp(x: f64) -> f64;
    fn opengams_log(x: f64) -> f64;
    fn opengams_power(x: f64, p: f64, out: *mut f64);
}

#[cfg(has_svml)]
fn supported() -> bool {
    std::is_x86_feature_detected!("avx512f")
        && std::is_x86_feature_detected!("avx512dq")
        && std::is_x86_feature_detected!("avx512bw")
        && std::is_x86_feature_detected!("avx512cd")
        && std::is_x86_feature_detected!("avx512vl")
        && std::is_x86_feature_detected!("fma")
}

pub fn exp(x: f64) -> f64 {
    #[cfg(has_svml)]
    if supported() {
        // SAFETY: supported platform and vector ISA, one scalar C double
        // in and out. The wrapper accepts all float bit patterns.
        return unsafe { opengams_exp(x) };
    }
    x.exp()
}

pub fn ln(x: f64) -> f64 {
    #[cfg(has_svml)]
    if supported() {
        // SAFETY: the CPU check covers the wrapper and the vector kernel.
        // No pointers cross this scalar C interface.
        return unsafe { opengams_log(x) };
    }
    x.ln()
}

pub fn powers(x: f64, p: f64) -> [f64; 3] {
    #[cfg(has_svml)]
    if supported() {
        let mut out = [0.; 3];
        // SAFETY: the CPU and OS support the vector instruction set.
        // The C wrapper stores exactly three unaligned doubles, and
        // does not retain the pointer to this local result.
        unsafe { opengams_power(x, p, out.as_mut_ptr()) }
        return out;
    }
    [x.powf(p), x.powf(p - 1.), x.powf(p - 2.)]
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn integer_exponents_and_domain_boundaries() {
        assert_eq!(exp(0.), 1.);
        assert_eq!(ln(1.), 0.);
        assert_eq!(ln(0.), f64::NEG_INFINITY);
        assert!(ln(-1.).is_nan());
        assert_eq!(powers(-2., 3.), [-8., 4., -2.]);
        assert_eq!(powers(0., 2.), [0., 0., 1.]);
        assert!(powers(-1., 0.5).iter().all(|v| v.is_nan()));
        assert!(powers(0., -1.).iter().all(|v| v.is_infinite()));
    }
    #[test]
    #[cfg(has_svml)]
    fn float64_array_rounding() {
        if supported() {
            assert_eq!(exp(-1.2), 0.3011942119122021);
            assert_eq!(ln(40.4), 3.698829784967104);
            assert_eq!(
                powers(0.2, 0.3),
                [0.6170338627200096, 3.0851693136000478, 15.425846568000239]
            );
        }
    }
}
