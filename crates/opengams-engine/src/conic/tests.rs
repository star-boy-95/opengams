use crate::{Job, run};
use serde_json::{Value, json};

const FREE: &str = "variables x, y, z; equations f, g;";

fn run_with(source: &str) -> Value {
    let mut out = run(&Job {
        source: format!("option qcp=clarabel, lp=clarabel, rmip=clarabel; {source}"),
        ..Job::default()
    });
    // Enough for a test, and short in a failure.
    json!({"solves": out["solves"].take(), "error": out["error"].take()})
}

/// The statuses and the objective of a model that minimizes z.
fn solve(rows: &str) -> (Value, u64, u64, f64) {
    let out = run_with(&format!(
        "{FREE} {rows} model m/all/; solve m using qcp min z;"
    ));
    let r = out["solves"][0].clone();
    assert_eq!(r["solver"], "clarabel", "{out}");
    let number = |name: &str| r[name].as_u64().unwrap_or(0);
    let objective = r["objective"].as_f64().unwrap_or(f64::NAN);
    (
        out,
        number("model_status"),
        number("solve_status"),
        objective,
    )
}

fn ready() -> bool {
    opengams_native::precise::available()
}

#[test]
fn convex_models_reach_their_proven_optimum() {
    if !ready() {
        return;
    }
    for (rows, best) in [
        ("f..z=e=sqr(x-1)+sqr(y-2)+x*y; g..x+y=l=2;", 1.),
        ("f..z=e=-x-y; g..sqr(x)+sqr(y)=l=2;", -2.),
        ("f..z=e=x**2+y**2; g..x+y=g=2;", 2.),
        ("f..sqr(x)+sqr(y-1)=l=z; g..x+y=e=5;", 8.),
        // The product with a fixed column is linear.
        ("f..z=e=x*y+sqr(x); g..x+y=g=1; y.fx=3;", -2.25),
        // One direction without curvature, held by the row alone.
        ("f..z=e=sqr(x+y)+x; g..x-y=e=2;", 0.9375),
        ("f..-2*z=e=-2*sqr(x)-2*y; g..x+y=g=1;", 0.75),
    ] {
        let (out, ms, ss, z) = solve(rows);
        assert_eq!((ms, ss), (2, 1), "{rows} {out}");
        assert!((z - best).abs() < 1e-6, "{rows} {z}");
    }
}

#[test]
fn marginals_follow_the_sense_of_the_objective() {
    if !ready() {
        return;
    }
    let out = run_with(
        "variables x, y, z; equations f, g, h; f..z=e=8*x+6*y-sqr(x)-sqr(y);
         g..sqr(x)+sqr(y)=l=4; h..-x=g=-100; model m/all/; solve m using qcp max z;",
    );
    let near = |v: &Value, x: f64| v.as_f64().is_some_and(|v| (v - x).abs() < 1e-5);
    let r = &out["solves"][0];
    // The slope 10-2*2 of the objective at the circle over its radius 4.
    assert!(near(&r["objective"], 16.), "{out}");
    assert!(
        near(&r["duals"][1], 1.5) && near(&r["duals"][2], 0.),
        "{out}"
    );
}

#[test]
fn a_verdict_without_a_solution_needs_a_proof() {
    if !ready() {
        return;
    }
    for (rows, status) in [
        ("f..z=e=sqr(x)+y; g..sqr(x)+sqr(y)=l=-1;", 4),
        ("f..z=e=sqr(x)+y; g..sqr(x)+sqr(y-3)=l=1; y.up=1;", 4),
        ("f..z=e=sqr(x)+y; g..x+y=l=2;", 3),
        ("f..z=e=sqr(x-y)-x; g..sqr(x-y)=l=2;", 3),
    ] {
        let (out, ms, ss, _) = solve(rows);
        assert_eq!((ms, ss), (status, 1), "{rows} {out}");
    }
}

#[test]
fn a_tiny_slope_without_a_limit_is_no_optimum() {
    if !ready() {
        return;
    }
    let (out, ms, ss, _) = solve("f..z=e=sqr(x)-1e-11*y; g..x+y=g=1;");
    assert!(ms != 2 && ms != 1, "{ms} {ss} {out}");
}

#[test]
fn limits_leave_the_last_point_without_a_claim() {
    if !ready() {
        return;
    }
    let rows = "f..z=e=sqr(x-1)+sqr(y-2)+x*y; g..x+y=l=2;";
    for (limit, status) in [("iterlim=0", 2), ("iterlim=2", 2), ("reslim=0", 3)] {
        let out = run_with(&format!(
            "{FREE} {rows} model m/all/; m.{limit}; solve m using qcp min z;"
        ));
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 7, "{out}");
        assert_eq!(r["solve_status"], status, "{out}");
    }
}

#[test]
fn a_model_that_is_not_convex_is_an_error() {
    if !ready() {
        return;
    }
    for (rows, text) in [
        ("f..z=e=x*y; g..x+y=l=2;", "nonconvex (not PSD)"),
        (
            "f..z=e=x; g..sqr(x)+sqr(y)=e=2;",
            "nonconvex quadratic equality constraint g",
        ),
        (
            "f..z=e=x; g..sqr(x)+sqr(y)=g=2;",
            "constraint g is nonconvex",
        ),
        (
            "f..z=e=exp(x)+y; g..x+y=g=2;",
            "unsupported op 'exp' in equation f",
        ),
        (
            "f..z=e=power(x,3)+y; g..x+y=g=2;",
            "got exponent 3.0 in equation f",
        ),
        ("f..z=e=x*x*y; g..x+y=g=2;", "degree > 2 in equation f"),
    ] {
        let out = run_with(&format!(
            "{FREE} {rows} model m/all/; solve m using qcp min z;"
        ));
        assert_eq!(out["error"]["kind"], "SolverError", "{rows} {out}");
        let message = out["error"]["message"].as_str().unwrap();
        assert!(
            message.starts_with("Clarabel ") && message.contains(text),
            "{message}"
        );
    }
}

#[test]
fn linear_models_pass_the_checks_of_every_linear_solver() {
    for (kind, sense, rows, status, best) in [
        (
            "lp",
            "min",
            "f..z=e=2*x+3*y; g..x+y=g=4; h..x-y=l=1;",
            1,
            9.5,
        ),
        (
            "lp",
            "max",
            "f..z=e=2*x+3*y; g..x+y=l=4; h..x-y=g=1;",
            1,
            9.5,
        ),
        (
            "rmip",
            "min",
            "f..z=e=x+y; g..3*x+y=g=1; h..x=l=1;",
            1,
            1. / 3.,
        ),
        (
            "lp",
            "min",
            "f..z=e=2*x+3*y; g..x+y=l=-4; h..x-y=l=1;",
            4,
            f64::NAN,
        ),
        (
            "lp",
            "min",
            "f..z=e=-2*x-3*y; g..x-y=l=4; h..x-y=g=1;",
            3,
            f64::NAN,
        ),
    ] {
        let out = run_with(&format!(
            "positive variables x, y; variable z; equations f, g, h; {rows}
             model m/all/; solve m using {kind} {sense} z;"
        ));
        let r = &out["solves"][0];
        assert_eq!(r["solver"], "clarabel", "{out}");
        assert_eq!(r["model_status"], status, "{out}");
        assert_eq!(r["solve_status"], 1, "{out}");
        if best.is_finite() {
            let z = r["objective"].as_f64().unwrap();
            assert!((z - best).abs() < 1e-7, "{out}");
        }
    }
}

#[test]
fn a_moved_point_is_measured_by_its_own_value() {
    // The point of the interior method is off by 1e-8 in x, which costs
    // millions. The gap allowed for that value would accept any z.
    for (slope, constant) in [("1e15", "999999999999999"), ("1e16", "1e16 + y")] {
        let out = run(&Job {
            source: format!(
                "positive variables x,y; x.up=1; y.up=1; variable z; equation f; f..z=e={slope}*x-{constant}; model m/all/; option lp=clarabel; solve m using lp max z;"
            ),
            ..Job::default()
        });
        let s = &out["solves"][0];
        assert!(
            s["solve_status"] == 4 || s["model_status"] == 1 && s["objective"] == 1.,
            "{out}"
        );
    }
}

#[test]
fn numbers_beyond_the_last_digit_of_a_float() {
    if !opengams_native::precise::available() {
        return;
    }
    for (rows, status, value) in [
        ("e..y-x=e=1e16-1;", 2, Some(1.)),
        ("e..y-x=e=1e16+8;", 4, None),
        ("e..x=g=3+3*((1e16+1)-1e16)*(1-x);", 2, Some(1.5)),
    ] {
        let out = run(&Job {
            source: format!(
                "positive variable x; variables y,z; y.fx=1e16; equations e,o; {rows} o..z=e=x; model m/all/; option qcp=clarabel; solve m using qcp min z;"
            ),
            ..Job::default()
        });
        let s = &out["solves"][0];
        assert_eq!(s["model_status"], status, "{rows} {out}");
        let found = s["objective"].as_f64();
        assert!(
            value.is_none() || found.zip(value).is_some_and(|(a, b)| (a - b).abs() < 1e-6),
            "{out}"
        );
    }
}

#[test]
fn rounding_leaves_the_verdicts_of_open_columns() {
    if !opengams_native::precise::available() {
        return;
    }
    // Slopes without a bound to hold them, dependent rows of a Hessian
    // and coordinates near zero once left these without a verdict.
    for (source, status) in [
        (
            "variables a,b,c,d,f,z; a.lo=-1.4;a.up=1.3;b.lo=-2.1; equations o,e;
            o..z=e=sqr(-1.32*b-1.19*c-2.94*d+2.16*f-0.74)+sqr(0.48*a+1.16*b-1.72*c+0.64*d-0.37*f+1.69)+1.88*a-2.78*b-0.07*c+1.06*d-1.16*f;
            e..-1.46*a-0.9*c-2.9*d=l=-2.76;",
            3,
        ),
        (
            "variables a,b,c,d,z; a.lo=-1.2;c.lo=-0.7;d.lo=-1.3; equations o,e;
            o..z=e=-1.95*a+0.32*b+1.04*c-0.32*d;
            e..sqr(1.51*a-2.29*d+5.246)+sqr(-1.84*a+1.38*b+1.32*d-1.58)
            +sqr(1.56*a-1.54*b+2.65*c-1.45*d-5.947)=l=16.2013;",
            3,
        ),
        (
            "variables a,b,c,z; a.lo=-1.5;a.up=2.3; equations o,e,f;
            o..z=e=-2.46*a-2.39*b+2.8*c; e..1.82*a-2.01*b+0.6*c=e=4.91; f..2.76*b-2.11*c=l=2.72;
            b.lo=-4.4;",
            2,
        ),
        (
            "variables a,b,z; equations o,e,f; o..z=e=sqr(1.93*a+0.44*b);
            e..2.91*a+2.4*b=g=5.99; f..0.29*a+0.24*b+1e4*sqr(a-b)=l=-0.5;",
            4,
        ),
    ] {
        let out = run_with(&format!(
            "{source} model m/all/; solve m using qcp min z;"
        ));
        assert_eq!(out["solves"][0]["model_status"], status, "{source} {out}");
    }
}
