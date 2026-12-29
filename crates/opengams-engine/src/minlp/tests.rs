use crate::{Job, run};
use serde_json::Value;

fn available() -> bool {
    opengams_native::nonlinear::available() && opengams_native::precise::available()
}

fn run_model(source: &str) -> Value {
    let output = run(&Job {
        source: source.into(),
        ..Job::default()
    });
    assert!(output["solves"][0].is_object(), "{source}: {output}");
    output
}

#[test]
fn integer_domains_and_objective() {
    if !available() {
        return;
    }
    for (bounds, n, z) in [
        ("n.lo=1.5;n.up=2.7;", 2., 1.),
        ("n.lo=-5;n.up=-1.5;", -2., 9.),
        ("n.fx=4;", 4., 9.),
    ] {
        let v = run_model(&format!(
            "integer variable n; variable z; positive variable x; {bounds}
             equation o; o..z=e=sqr(n-1)+sqr(x-0.5); model m/all/; solve m using miqcp min z;"
        ));
        let sol = &v["solves"][0];
        assert_eq!(sol["model_status"], 1, "{sol}");
        assert_eq!(sol["solver"], "minlp");
        assert_eq!(sol["primal"][1], n);
        assert!((sol["objective"].as_f64().unwrap() - z).abs() < 1e-6);
    }
    for bounds in ["n.fx=0.5;", "n.lo=1.5;n.up=1.7;"] {
        let v = run_model(&format!(
            "integer variable n;variable z;{bounds}equation o;o..z=e=sqr(n); model m/all/; solve m using minlp min z;"
        ));
        assert_eq!(v["solves"][0]["model_status"], 10);
        assert_eq!(v["solves"][0]["primal"].as_array().unwrap().len(), 0);
    }
}

#[test]
fn nonlinear_integer_infeasibility_needs_an_empty_box() {
    if !available() {
        return;
    }
    for row in [
        "sqr(n)=e=47",
        "sqr(n)+sqr(x)=l=-1",
        "exp(x)+n=l=0.5",
        "log(-x)=l=5",
    ] {
        let out = run_model(&format!(
            "integer variable n;n.up=10; positive variable x;variable z;
             equations c,o;c..{row};o..z=e=n+sqr(x);model m/all/; solve m using minlp min z;"
        ));
        let sol = &out["solves"][0];
        assert_eq!(sol["model_status"], 10, "{row}: {sol}");
        assert!(sol["primal"].as_array().unwrap().is_empty());
    }
}

#[test]
fn nonconvex_leaves_and_limits_keep_their_gaps() {
    if !available() {
        return;
    }
    let source = "binary variable b; variables y,z;y.lo=-3;y.up=3;y.l=2;
         equation o;o..z=e=power(y,4)-8*sqr(y)+y+2*b*y+b;model m/all/;";
    for (limit, ms, ss) in [("", 8, 1), ("m.reslim=0;", 14, 3), ("m.iterlim=0;", 14, 2)] {
        let out = run_model(&format!("{source}{limit}solve m using minlp min z;"));
        let sol = &out["solves"][0];
        assert_eq!(sol["model_status"], ms, "{sol}");
        assert_eq!(sol["solve_status"], ss, "{sol}");
        assert_eq!(!sol["primal"].as_array().unwrap().is_empty(), ms == 8);
    }
}

#[test]
fn free_rows_and_binary_domain_are_checked_after_rounding() {
    if !available() {
        return;
    }
    let out = run_model(
        "binary variable b;b.up=7;variable z;equations o,c;
        o..z=e=sqr(b);c..log(b)=n=0;model m/all/;solve m using minlp min z;",
    );
    let sol = &out["solves"][0];
    assert_eq!(sol["model_status"], 8, "{sol}");
    assert_eq!(sol["primal"][1], 1.);
    assert_eq!(sol["objective"], 1.);
    assert!(sol["duals"].as_array().unwrap().is_empty());
}

#[test]
fn cancellation_at_the_start_prevents_a_definite_claim() {
    if !available() {
        return;
    }
    for row in ["sqr(x)+1e16-1e16=g=4", "(1e16+1)-1e16-x=l=0"] {
        let v = run_model(&format!(
            "integer variable n;n.up=2;positive variable x;variable z;
             equations o,c; c..{row};o..z=e=x+sqr(n); model m/all/; solve m using minlp min z;"
        ));
        let sol = &v["solves"][0];
        assert_eq!(sol["model_status"], 7, "{sol}");
        assert_eq!(sol["solve_status"], 4, "{sol}");
    }
}
