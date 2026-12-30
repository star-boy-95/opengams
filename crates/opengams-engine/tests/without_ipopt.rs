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
