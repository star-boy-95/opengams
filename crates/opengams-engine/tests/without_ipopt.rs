//! A host without the IPOPT library still solves nonlinear models, with
//! the built-in solvers. The library is loaded once for each process, so
//! these programs run in one of their own.
#![cfg(feature = "native")]
use std::io::Write;
use std::process::{Command, Stdio};

fn run(source: &str) -> serde_json::Value {
    let mut child = Command::new(env!("CARGO_BIN_EXE_ogrun"))
        .arg("--json")
        .env("OPENGAMS_IPOPT_LIB", "/nonexistent/libipopt.so")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let job = serde_json::json!({ "source": source }).to_string();
    let mut input = child.stdin.take().unwrap();
    input.write_all(job.as_bytes()).unwrap();
    drop(input);
    serde_json::from_slice(&child.wait_with_output().unwrap().stdout).unwrap()
}

#[test]
fn builtin_solvers_take_nonlinear_models() {
    if !opengams_native::precise::available() {
        return;
    }
    for (body, kind, solver, status, objective) in [
        ("z=e=sqr(x-1)+1", "nlp", "auglag", 2, 1.),
        // The start is a saddle. The curvature check needs eigenvalues.
        ("z=e=sqr(x)-sqr(y)+power(y,4)", "nlp", "auglag", 2, -0.25),
        ("z=e=sqr(n-2.6)", "rminlp", "auglag", 2, 0.),
        ("z=e=sqr(n-2.6)", "miqcp", "minlp", 1, 0.16),
        ("z=e=sqr(n-2.6)+exp(x)-2*x", "minlp", "minlp", 1, 0.773706),
    ] {
        let out = run(&format!(
            "variables x,y,z; integer variable n; equation o; o.. {body};
             model m/all/; solve m using {kind} min z;"
        ));
        let result = &out["solves"][0];
        assert_eq!(result["solver"], solver, "{out}");
        assert_eq!(result["model_status"], status, "{out}");
        let value = result["objective"].as_f64().unwrap_or(0.);
        assert!((value - objective).abs() < 1e-5, "{out}");
    }
}

#[test]
fn an_integer_solution_does_not_rest_on_the_tolerance() {
    if !opengams_native::precise::available() {
        return;
    }
    // Without y the row leaves only x=0, but x=1e-3 is within the tolerance.
    for (objective, row, x_up, optimum) in [
        ("2*y-x", "sqr(x)=l=y", 10., 0.),
        ("0.5*y-x", "sqr(x)=l=y", 10., -0.5),
        ("2*y-log(1+x)", "sqr(x)=l=3*y", 10., 0.),
        ("2*y-x", "sqr(x)=l=0.25+y", 10., -0.5),
        ("2*y+sqr(x-1)", "power(x,4)=l=y", 10., 1.),
        ("2*y-x", "x=l=y", 1e-3, 0.),
        ("sqr(x-0.6)+sqr(w-0.4)+2*y", "x*w=e=y", 5., 0.16),
    ] {
        let out = run(&format!(
            "variables z; binary variable y; positive variables x,w; x.up={x_up};
             w.up=5; equations o,e; o.. z=e={objective}; e.. {row}; model m/all/;
             m.optcr=0; solve m using minlp min z;"
        ));
        let result = &out["solves"][0];
        assert_eq!(result["model_status"], 1, "{objective} {row}: {out}");
        let value = result["objective"].as_f64().unwrap();
        assert!((value - optimum).abs() < 1e-6, "{objective} {row}: {out}");
    }
}

#[test]
fn a_product_within_the_tolerance_does_not_replace_a_proven_minimum() {
    if !opengams_native::precise::available() {
        return;
    }
    // At x*w=1e-6 the objective is 1.3e-6 below its optimum, 0.45**2.
    let out = run(
        "variables x,w,z; binary variable y; integer variable n; n.up=3;
         x.lo=-2; w.lo=0; x.up=5; w.up=5; equations o,c,d; c.. x*w=e=1.42*y;
         o.. z=e=sqr(x-0.62)+sqr(w-0.45)+1.63*y; d.. x*w=l=n; model m/all/;
         m.optcr=0; solve m using minlp min z;",
    );
    let result = &out["solves"][0];
    assert_eq!(result["model_status"], 1, "{out}");
    let value = result["objective"].as_f64().unwrap();
    assert!((value - 0.2025).abs() < 1e-6, "{out}");
}

#[test]
fn a_request_for_ipopt_names_the_missing_library() {
    for (solver, text) in [
        ("ipopt", "Solver 'ipopt' is registered but not installed"),
        ("conopt", "Requested solver 'conopt' is a commercial solver"),
    ] {
        let out = run(&format!(
            "variables x,z; equation o; o.. z=e=sqr(x); model m/all/;
             option nlp={solver}; solve m using nlp min z;"
        ));
        assert_eq!(out["error"]["kind"], "SolverError", "{out}");
        assert!(out["error"]["message"].as_str().unwrap().starts_with(text));
    }
}

#[test]
fn the_shares_of_a_portfolio_are_exact_when_its_variance_is_tiny() {
    if !opengams_native::precise::available() {
        return;
    }
    // The search ends 1.9e-6 of the variance above the least one. Some shares
    // are so close to zero there that only the covariances as written prove
    // that the objective is convex, and the better point follows from that.
    let out = run(include_str!("portfolio.gms"));
    let result = &out["solves"][0];
    assert_eq!(result["model_status"], 2, "{out}");
    let value = result["objective"].as_f64().unwrap();
    assert!((value / 1.8640475369328837e-6 - 1.).abs() < 1e-9, "{out}");
}
