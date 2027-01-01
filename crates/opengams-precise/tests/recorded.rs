// MPFR at 1024 bits with RNDD and RNDU, converted to binary64 in the same
// direction. Runs even on hosts without MPFR. Linux also checks full limbs.
use opengams_precise::{Binary, Direction::*, Real, Unary};

#[test]
fn recorded_mpfr_endpoints() {
    let x = Real::new(0.75, 448).unwrap();
    let y = Real::new(1.375, 448).unwrap();
    let check = |name: &str, lo: f64, hi: f64, expected_lo: f64, expected_hi: f64| {
        assert!(lo <= expected_lo && hi >= expected_hi, "{name} inward");
        assert!(
            lo >= expected_lo.next_down() && hi <= expected_hi.next_up(),
            "{name} wide"
        );
    };
    for (op, lo, hi) in [
        (Unary::Neg, -0.75, -0.75),
        (Unary::Abs, 0.75, 0.75),
        (Unary::Sqrt, 0.8660254037844386, 0.8660254037844387),
        (Unary::Exp, 2.1170000166126743, 2.117000016612675),
        (Unary::Log, -0.28768207245178096, -0.2876820724517809),
        (Unary::Log10, -0.12493873660829996, -0.12493873660829995),
        (Unary::Log2, -0.41503749927884387, -0.4150374992788438),
        (Unary::Sin, 0.6816387600233341, 0.6816387600233342),
        (Unary::Cos, 0.7316888688738208, 0.7316888688738209),
        (Unary::Tan, 0.9315964599440724, 0.9315964599440725),
        (Unary::Asin, 0.848062078981481, 0.8480620789814811),
        (Unary::Acos, 0.7227342478134156, 0.7227342478134157),
        (Unary::Atan, 0.6435011087932844, 0.6435011087932845),
        (Unary::Sinh, 0.8223167319358299, 0.82231673193583),
        (Unary::Cosh, 1.2946832846768446, 1.2946832846768448),
        (Unary::Tanh, 0.6351489523872873, 0.6351489523872874),
        (Unary::Floor, 0.0, 0.0),
        (Unary::Ceil, 1.0, 1.0),
        (Unary::Round, 1.0, 1.0),
        (Unary::Trunc, 0.0, 0.0),
        (Unary::Erf, 0.7111556336535151, 0.7111556336535152),
        (Unary::Erfc, 0.28884436634648486, 0.2888443663464849),
        (Unary::Gamma, 1.2254167024651776, 1.2254167024651779),
        (Unary::LogGamma, 0.20328095143129535, 0.20328095143129538),
        (Unary::Digamma, -1.0858608797864724, -1.0858608797864722),
    ] {
        let [lower, upper] = x.unary_bounds(op).unwrap();
        check(
            &format!("{op:?}"),
            lower.double(Down),
            upper.double(Up),
            lo,
            hi,
        );
    }
    for (op, lo, hi) in [
        (Binary::Add, 2.125, 2.125),
        (Binary::Sub, -0.625, -0.625),
        (Binary::Mul, 1.03125, 1.03125),
        (Binary::Div, 0.5454545454545454, 0.5454545454545455),
        (Binary::Atan2, 0.49934672168013006, 0.4993467216801301),
        (Binary::Pow, 0.6733009653847651, 0.6733009653847652),
        (Binary::Min, 0.75, 0.75),
        (Binary::Max, 1.375, 1.375),
    ] {
        let [lower, upper] = x.binary_bounds(op, &y).unwrap();
        check(
            &format!("{op:?}"),
            lower.double(Down),
            upper.double(Up),
            lo,
            hi,
        );
    }
}

#[test]
fn paired_cancellation_and_domain() {
    let x = Real::new(-1., 448).unwrap();
    let [lo, hi] = x.binary_bounds(Binary::Sub, &x).unwrap();
    assert_eq!(lo.double(Down).to_bits(), hi.double(Up).to_bits());
    assert!(x.unary_bounds(Unary::Log).is_none());
    // Catastrophic binary64 cancellation retains the exact residual.
    let big = Real::new(1e16, 448).unwrap();
    let one = Real::new(1., 448).unwrap();
    let sum = big.binary(Binary::Add, &one, Down).unwrap();
    let diff = sum.binary(Binary::Sub, &big, Down).unwrap();
    assert_eq!(diff.double(Down), 1.);
    assert_eq!(diff.double(Up), 1.);
    // Subnormal round-trip in both directions.
    for v in [
        f64::from_bits(1),
        -f64::from_bits(1),
        f64::from_bits((1u64 << 52) - 1),
        f64::MIN_POSITIVE,
    ] {
        let r = Real::new(v, 448).unwrap();
        assert_eq!(r.double(Down).to_bits(), v.to_bits());
        assert_eq!(r.double(Up).to_bits(), v.to_bits());
    }
    // erfc(10) has tight positive tail bound.
    let [lo, hi] = Real::new(10., 448)
        .unwrap()
        .unary_bounds(Unary::Erfc)
        .unwrap();
    assert!(lo.double(Down) >= 0. && hi.double(Up) < 1e-40);
}
