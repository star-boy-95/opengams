//! Optional high-accuracy vector power used by the reference's float64
//! arrays on AVX-512. Only the solver tape uses this rounding convention.
//! Source arithmetic keeps the ordinary scalar implementation.

#[cfg(has_svml)]
unsafe extern "C" {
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
        assert_eq!(powers(-2., 3.), [-8., 4., -2.]);
        assert_eq!(powers(0., 2.), [0., 0., 1.]);
        assert!(powers(-1., 0.5).iter().all(|v| v.is_nan()));
        assert!(powers(0., -1.).iter().all(|v| v.is_infinite()));
    }
    #[test]
    #[cfg(has_svml)]
    fn float64_array_rounding() {
        if supported() {
            assert_eq!(
                powers(0.2, 0.3),
                [0.6170338627200096, 3.0851693136000478, 15.425846568000239]
            );
        }
    }
}
