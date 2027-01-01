use super::*;
use opengams_native::precise as m;
const P: u16 = 448;
fn exact(a: &Real) -> m::Real {
    // Reconstruct every limb exactly, rather than compare after a lossy
    // conversion to double that could conceal an inward rounding error.
    use m::{Binary::*, Direction::Up};
    let n = |x| m::Real::new(x, 1024).unwrap();
    let (ws, _, sign, e, _) = a.x.as_raw_parts().unwrap();
    let mut v = n(0.);
    for &w in ws.iter().rev() {
        for u in [(w >> 32) as u32, w as u32] {
            v = v
                .binary(Mul, &n(4294967296.), Up)
                .unwrap()
                .binary(Add, &n(u as f64), Up)
                .unwrap();
        }
    }
    let factor = n(2.)
        .binary(Pow, &n((e - 64 * ws.len() as i32) as f64), Up)
        .unwrap();
    v = v.binary(Mul, &factor, Up).unwrap();
    if sign == Sign::Neg {
        v.unary(m::Unary::Neg, Up).unwrap()
    } else {
        v
    }
}
fn check(a: Option<Real>, b: Option<m::Real>, d: Direction, label: &str) -> bool {
    let Some(a) = a else { return false };
    let b = b.unwrap_or_else(|| panic!("unexpected value {label}"));
    let v = exact(&a);
    let side = if d == Up {
        m::Direction::Up
    } else {
        m::Direction::Down
    };
    assert_eq!(v.double(side), a.double(d), "conversion {label}");
    assert_ne!(
        v.compare(&b),
        if d == Up {
            Ordering::Less
        } else {
            Ordering::Greater
        },
        "inward {label} {d:?} {} {}",
        a.double(d),
        b.double(side)
    );
    true
}
fn inputs() -> Vec<f64> {
    let mut xs = vec![
        0.,
        -0.,
        f64::from_bits(1),
        -f64::from_bits(1),
        f64::from_bits((1u64 << 52) - 1),
        -f64::from_bits((1u64 << 52) - 1),
        f64::MIN_POSITIVE,
        -f64::MIN_POSITIVE,
        f64::MAX,
        -f64::MAX,
        1e30,
        -1e30,
        10.,
        -10.,
        200.,
        -200.,
    ];
    for a in [
        0.5f64,
        1.,
        2.,
        3.,
        std::f64::consts::FRAC_PI_2,
        std::f64::consts::PI,
        6.,
        32.,
    ] {
        for y in [a, -a] {
            xs.extend([y.next_down(), y, y.next_up()])
        }
    }
    let mut s = 12345u64;
    for _ in 0..256 {
        s = s.wrapping_mul(6364136223846793005).wrapping_add(1);
        xs.push((s as i64 as f64) / i64::MAX as f64 * 4.);
    }
    xs
}
macro_rules! oracle {
    ($($op:ident),*)=>{$(
        #[allow(non_snake_case)]
        #[test] fn $op(){
            if !m::available(){return}
            let mut ok=0;
            for x in inputs(){
                for (d,md) in [(Down,m::Direction::Down),(Up,m::Direction::Up)]{
                    let a=Real::new(x,P).unwrap();
                    assert_eq!(a.double(d),x);
                    let b=m::Real::new(x,1024).unwrap();
                    if check(a.unary(Unary::$op,d),b.unary(m::Unary::$op,md),d,&format!("{} {x}",stringify!($op))){ok+=1}
                }
            }
            assert!(ok>80,"too few finite results {ok}");
        }
    )*}
}
oracle!(
    Neg, Abs, Sqrt, Exp, Log, Log10, Log2, Sin, Cos, Tan, Asin, Acos, Atan, Sinh, Cosh, Tanh,
    Floor, Ceil, Round, Trunc
);
#[test]
fn binary() {
    if !m::available() {
        return;
    }
    let xs = inputs();
    for (i, &x) in xs.iter().enumerate() {
        let y = xs[(i * 131 + 9) % xs.len()];
        for (d, md) in [(Down, m::Direction::Down), (Up, m::Direction::Up)] {
            macro_rules! try_op {
                ($op:ident) => {{
                    let a = |v| Real::new(v, P).unwrap();
                    let b = |v| m::Real::new(v, 1024).unwrap();
                    check(
                        a(x).binary(Binary::$op, &a(y), d),
                        b(x).binary(m::Binary::$op, &b(y), md),
                        d,
                        &format!("{} {x} {y}", stringify!($op)),
                    );
                }};
            }
            try_op!(Add);
            try_op!(Sub);
            try_op!(Mul);
            try_op!(Div);
            try_op!(Pow);
            try_op!(Atan2);
            try_op!(Min);
            try_op!(Max);
        }
    }
}
#[test]
fn decimals() {
    if !m::available() {
        return;
    }
    for v in [
        "0",
        "0.5",
        "2",
        "-1",
        "1.00001",
        "1e-300",
        "3.257e10",
        "123456789e-9",
    ] {
        for digits in [2, 8, 32, 128] {
            for (op, reference) in [
                (Unary::Sqrt, m::Unary::Sqrt),
                (Unary::Log, m::Unary::Log),
                (Unary::Exp, m::Unary::Exp),
            ] {
                assert_eq!(
                    decimal_function(v, op, digits),
                    m::decimal_function(v, reference, digits),
                    "{v} {op:?}"
                );
            }
        }
    }
}
oracle!(Erf, Erfc, Gamma, LogGamma, Digamma);
#[test]
#[ignore = "explicit timing run only"]
fn timing() {
    use std::{hint::black_box, time::Instant};
    assert!(m::available());
    macro_rules! time {
        ($name:ident,$n:expr,$op:ident) => {
            let v = $name::Real::new(1.375, 448).unwrap();
            let start = Instant::now();
            for _ in 0..$n {
                black_box(v.unary($name::Unary::$op, $name::Direction::Down).unwrap());
            }
            println!(
                "{} {} {:.3} us",
                stringify!($name),
                stringify!($op),
                start.elapsed().as_secs_f64() * 1e6 / $n as f64
            );
        };
    }
    use crate as portable;
    macro_rules! pair {
        ($op:ident,$n:expr) => {
            time!(portable, $n, $op);
            time!(m, $n, $op)
        };
    }
    pair!(Sqrt, 10000);
    pair!(Exp, 2000);
    pair!(Log, 2000);
    pair!(Sin, 2000);
    pair!(Erf, 200);
    pair!(Gamma, 100);
}
#[test]
fn domains_and_limits() {
    let n = |x| Real::new(x, 448).unwrap();
    assert!(Real::new(f64::NAN, 448).is_none());
    assert!(Real::new(f64::INFINITY, 448).is_none());
    assert!(Real::new(1., 52).is_none());
    assert!(Real::new(1., 4097).is_none());
    assert!(n(0.).unary(Unary::Log, Up).is_none());
    assert!(n(-1.).unary(Unary::Sqrt, Down).is_none());
    assert!(n(1.1).unary(Unary::Asin, Up).is_none());
    assert!(n(-1.1).unary(Unary::Acos, Down).is_none());
    assert!(n(-2.).unary(Unary::Gamma, Down).is_none());
    assert!(n(0.).unary(Unary::Gamma, Up).is_none());
    assert!(n(-0.5).unary(Unary::LogGamma, Up).is_none());
    assert!(n(-3.).unary(Unary::Digamma, Down).is_none());
    assert!(n(1.).binary(Binary::Div, &n(0.), Up).is_none());
    assert!(n(-1.).binary(Binary::Pow, &n(0.5), Up).is_none());
    assert!(n(0.).binary(Binary::Pow, &n(-1.), Up).is_none());
    assert!(n(0.).binary(Binary::Atan2, &n(0.), Up).is_none());
    assert!(n(50000.).unary(Unary::Exp, Up).is_none());
    assert!(n(-50000.).unary(Unary::Exp, Down).is_none());
    // Extreme intermediate exponent refuses trig rather than exhausting memory.
    let huge = n(2.).binary(Binary::Pow, &n(4096.), Up).unwrap();
    assert!(huge.unary(Unary::Sin, Down).is_none());
    assert!(huge.unary(Unary::Cos, Up).is_none());
    assert!(huge.unary(Unary::Tan, Up).is_none());
    for x in [-2., -1., 0.25, 1.25, 2.] {
        for y in [-7., -4., -1., 0., 1., 2., 3., 5.] {
            for (d, md) in [(Down, m::Direction::Down), (Up, m::Direction::Up)] {
                if m::available() {
                    assert!(check(
                        n(x).binary(Binary::Pow, &n(y), d),
                        m::Real::new(x, 1024).unwrap().binary(
                            m::Binary::Pow,
                            &m::Real::new(y, 1024).unwrap(),
                            md
                        ),
                        d,
                        "integer power"
                    ));
                }
            }
        }
    }
    // Check atan2 across all axes and quadrants against MPFR.
    if m::available() {
        for x in [-1e300, -1., -0., 0., 1., 1e300] {
            for y in [-1e300, -1., -0., 0., 1., 1e300] {
                if x == 0. && y == 0. {
                    continue;
                }
                for (d, md) in [(Down, m::Direction::Down), (Up, m::Direction::Up)] {
                    assert!(check(
                        n(x).binary(Binary::Atan2, &n(y), d),
                        m::Real::new(x, 1024).unwrap().binary(
                            m::Binary::Atan2,
                            &m::Real::new(y, 1024).unwrap(),
                            md
                        ),
                        d,
                        &format!("atan2 {x} {y}")
                    ));
                }
            }
        }
    }
}
