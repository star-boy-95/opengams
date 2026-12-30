/* Scalar C ABI for the optional, separately supplied vector math library.
 * One call computes the powers for a value and its two derivatives.
 * The five unused lanes evaluate 1**1 to avoid spurious domain errors.
 */
#include <immintrin.h>

extern __m512d __svml_pow8_ha(__m512d base, __m512d exponent);

void opengams_power(double x, double p, double out[3]) {
    const __m512d bases = _mm512_setr_pd(x, x, x, 1, 1, 1, 1, 1);
    const __m512d powers = _mm512_setr_pd(p, p - 1, p - 2, 1, 1, 1, 1, 1);
    const __m512d values = __svml_pow8_ha(bases, powers);
    _mm512_mask_storeu_pd(out, 7, values);
}

extern __m512d __svml_exp8_ha(__m512d);
extern __m512d __svml_log8_ha(__m512d);

double opengams_exp(double x) {
    return _mm_cvtsd_f64(_mm512_castpd512_pd128(__svml_exp8_ha(_mm512_set1_pd(x))));
}

double opengams_log(double x) {
    return _mm_cvtsd_f64(_mm512_castpd512_pd128(__svml_log8_ha(_mm512_set1_pd(x))));
}
