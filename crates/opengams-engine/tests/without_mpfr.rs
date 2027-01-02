//! A host without MPFR confirms only what binary64 alone proves. The library
//! is loaded once for each process, so these programs run in one of their own.
#![cfg(feature = "native")]
use opengams_engine::{Job, run};
use opengams_native::precise;

fn solve(equations: &str) -> (i64, i64) {
    let missing = std::env::temp_dir().join("opengams-no-such-library/libmpfr");
    // SAFETY: there is nothing at this path to load.
    assert!(!unsafe { precise::configure(&missing) } && !precise::available());
    let source = format!(
        "variable x; equations f,e; f.. x =e= 1; e.. {equations}; x.l=1;
         model m/all/; option cns=mcp; solve m using cns;"
    );
    let out = run(&Job {
        source,
        ..Job::default()
    });
    let solved = &out["solves"][0];
    assert_eq!(solved["primal"][0], 1., "{out}");
    let status = |name: &str| solved[name].as_i64().unwrap();
    (status("model_status"), status("solve_status"))
}

/// The slope of the first row is 1e-20. Rounding hides it, and the solver sees
/// none, as in a constant row. That gives no right to the absolute tolerance.
#[test]
fn a_hidden_slope_earns_no_tolerance() {
    for row in [
        "x*x-2*x+1+1e-20*x =g= 1e-7",
        "x*x-2*x+1+1e-20*x =l= -1e-7",
        "sqr(x)-2*x+1 =g= 1e-7",
    ] {
        assert_eq!(solve(row), (7, 4), "{row}");
    }
}

#[test]
fn certain_rows_keep_their_verdict() {
    for (row, status) in [
        ("3*x*x =g= 3", (16, 1)),
        ("3*x*x =g= 3+1e-7", (16, 1)),
        ("sqrt(x)/3 =l= 1", (16, 1)),
        // Its range is known only to a library with more digits.
        ("exp(x-1) =g= 0.5", (7, 4)),
        ("x**1.5 =g= 0.5", (7, 4)),
    ] {
        assert_eq!(solve(row), status, "{row}");
    }
}
