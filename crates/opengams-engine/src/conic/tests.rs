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
fn tiny_lp_objectives_solve_accurately_and_keep_marginals() {
    for scale in [1e-4, 1e-6, 1e-8, 1e-9, 1e-10, 1e-11, 1e-12, 1e-14] {
        let out = run_with(&format!(
            "positive variables x, y; variable z; equations o, c;
             o.. z =e= {scale}*x + {}*y; c.. x + y =g= 1;
             model m/all/; solve m using lp min z;",
            2. * scale
        ));
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 1, "min {scale}: {out}");
        assert_eq!(r["solve_status"], 1, "min {scale}: {out}");
        let z = r["objective"].as_f64().unwrap();
        assert!((z - scale).abs() <= 1e-6 * scale, "min {scale}: z={z}");
        let dual_c = r["duals"][1].as_f64().unwrap();
        let red_x = r["reduced_costs"][1].as_f64().unwrap();
        let red_y = r["reduced_costs"][2].as_f64().unwrap();
        assert!(
            (dual_c - scale).abs() <= 1e-5 * scale,
            "min {scale}: dual_c={dual_c}"
        );
        assert!(red_x.abs() <= 1e-5 * scale, "min {scale}: red_x={red_x}");
        assert!(
            (red_y - scale).abs() <= 1e-5 * scale,
            "min {scale}: red_y={red_y}"
        );
    }
    for scale in [1e-4, 1e-8, 1e-10, 1e-12, 1e-14] {
        let out = run_with(&format!(
            "positive variables x, y; variable z; equations o, c;
             o.. z =e= {scale}*x + {}*y; c.. x + y =l= 1;
             model m/all/; solve m using lp max z;",
            2. * scale
        ));
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 1, "max {scale}: {out}");
        assert_eq!(r["solve_status"], 1, "max {scale}: {out}");
        let z = r["objective"].as_f64().unwrap();
        assert!((z - 2. * scale).abs() <= 1e-6 * scale, "max {scale}: z={z}");
        let dual_c = r["duals"][1].as_f64().unwrap();
        let red_x = r["reduced_costs"][1].as_f64().unwrap();
        let red_y = r["reduced_costs"][2].as_f64().unwrap();
        assert!(
            (dual_c - 2. * scale).abs() <= 1e-5 * scale,
            "max {scale}: dual_c={dual_c}"
        );
        assert!(
            (red_x + scale).abs() <= 1e-5 * scale,
            "max {scale}: red_x={red_x}"
        );
        assert!(red_y.abs() <= 1e-5 * scale, "max {scale}: red_y={red_y}");
    }
    // Additive constant with tiny linear terms, both min and max.
    for (sense, op, expected_x, expected_y, expected_dual) in
        [("min", "=g=", 1., 0., 1e-10), ("max", "=l=", 0., 1., 2e-10)]
    {
        let out = run_with(&format!(
            "positive variables x, y; variable z; equations o, c;
             o.. z =e= 1000 + 1e-10*x + 2e-10*y; c.. x + y {op} 1;
             model m/all/; solve m using lp {sense} z;"
        ));
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 1, "const {sense}: {out}");
        assert_eq!(r["solve_status"], 1, "const {sense}: {out}");
        let x = r["primal"][1].as_f64().unwrap();
        let y = r["primal"][2].as_f64().unwrap();
        assert!(
            (x - expected_x).abs() < 1e-6 && (y - expected_y).abs() < 1e-6,
            "const {sense}: x={x} y={y}"
        );
        let dual_c = r["duals"][1].as_f64().unwrap();
        assert!(
            (dual_c - expected_dual).abs() <= 1e-5 * expected_dual,
            "const {sense}: dual_c={dual_c}"
        );
    }
    // Exact zero optimal objective must still be confirmed.
    for rows in [
        "o.. z =e= 1e-10*x + 2e-10*y; c.. x + y =g= 0;",
        "o.. z =e= 1e-10*x - 1e-10*y; c.. x - y =e= 0;",
    ] {
        let out = run_with(&format!(
            "positive variables x, y; variable z; equations o, c; {rows}
             model m/all/; solve m using lp min z;"
        ));
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 1, "zero {rows}: {out}");
        assert_eq!(r["solve_status"], 1, "zero {rows}: {out}");
        assert!(
            r["objective"].as_f64().is_some_and(|z| z.abs() < 1e-18),
            "zero {rows}: {out}"
        );
    }
}

#[test]
fn a_zero_optimum_keeps_its_status() {
    // The interior point misses zero by about 1e-10 of the costs.
    for rows in [
        "f..z=e=p+q; g..5*x+4*y+p-q=e=0.5;",
        "f..z=e=0.01*p+0.01*q; g..5*x+4*y+p-q=e=0.5;",
        "f..z=e=0.001*p+0.0025*q; g..5*x+4*y+p-q=e=0.5;",
        "f..z=e=3*y; g..2*x+3*y=l=0.2;",
        "f..z=g=0; g..2*x=g=0.6;",
    ] {
        let out = run_with(&format!(
            "positive variables x, y, p, q; variable z; equations f, g; {rows}
             model m/all/; solve m using lp min z;"
        ));
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 1, "{rows} {out}");
        assert_eq!(r["solve_status"], 1, "{rows} {out}");
        let z = r["objective"].as_f64().unwrap();
        assert!(z.abs() <= 1e-9, "{rows} {z}");
    }
}

#[test]
fn tiny_objectives_keep_their_status_with_highs() {
    if !opengams_native::HAS_HIGHS {
        return;
    }
    let solve = |source: &str| {
        let mut out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        out["solves"][0].take()
    };
    for (constant, best) in [("", 1e-12), ("1000 +", 1000.000000000001)] {
        let r = solve(&format!(
            "option lp=highs; positive variables x, y; variable z; equations o, c;
             o.. z =e= {constant} 1e-12*x + 2e-12*y; c.. x + y =g= 1;
             model m/all/; solve m using lp min z;"
        ));
        assert_eq!(
            (&r["model_status"], &r["solve_status"]),
            (&json!(1), &json!(1)),
            "{r}"
        );
        assert!(
            (r["objective"].as_f64().unwrap() - best).abs() <= 1e-15 * best.max(1.),
            "{r}"
        );
    }
    // The automatic choice takes HiGHS for this many columns.
    for choice in ["", "option lp=highs;"] {
        let r = solve(&format!(
            "{choice} set i/1*300/; positive variables x(i); variable z; equations o, c;
             o.. z =e= sum(i, 1e-11*ord(i)*x(i)); c.. sum(i, x(i)) =g= 1;
             model m/all/; solve m using lp min z;"
        ));
        assert_eq!(
            (&r["model_status"], &r["solve_status"]),
            (&json!(1), &json!(1)),
            "{choice}"
        );
        assert_eq!(r["solver"], "highs", "{choice}");
    }
}

#[test]
fn a_constant_that_cancels_the_costs_allows_no_larger_gap() {
    // 1e-6 of the 1,000 would allow 10,000 times the minimum.
    for (costs, demand) in [
        ("1e-7*x + 2e-7*y", "10000000001"),
        ("x + 2*y", "1000.0000001"),
    ] {
        let mut out = run(&Job {
            source: format!(
                "option lp=clarabel; positive variables x, y; variable z; equations o, c;
                 o.. z =e= {costs} - 1000; c.. x + y =g= {demand};
                 model m/all/; solve m using lp min z;"
            ),
            ..Job::default()
        });
        let r = out["solves"][0].take();
        let far = (r["objective"].as_f64().unwrap() - 1e-7).abs() > 2e-9;
        assert!(r["model_status"] != 1 || !far, "{r}");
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

#[test]
fn tiny_objectives_are_solved_accurately_and_guarded() {
    if !ready() {
        return;
    }
    // Scaling a tiny objective by a power of two lets Clarabel reach full accuracy,
    // while the tightened gap guard prevents confirming an inaccurate tiny-objective point.
    for (source, expected_obj, expected_x) in [
        (
            "variables x,z; x.lo=-100; x.up=100; equation f; f.. z=e=1e-12*sqr(x-10);
             model m/all/; solve m using qcp min z;",
            0.,
            10.,
        ),
        (
            "variables x,z; x.lo=-100; x.up=100; equation f; f.. z=e=1000+1e-12*sqr(x-10);
             model m/all/; solve m using qcp min z;",
            1000.,
            10.,
        ),
        (
            "positive variables x,y; x.up=1000; y.up=1000; variable z; equations f,g;
             f.. z=e=1e-10*(x+y); g.. x+y=g=1; model m/all/; solve m using qcp min z;",
            1e-10,
            f64::NAN,
        ),
    ] {
        let out = run_with(source);
        let s = &out["solves"][0];
        assert_eq!(s["model_status"], 2, "{source} {out}");
        assert_eq!(s["solve_status"], 1, "{source} {out}");
        let obj = s["objective"].as_f64().unwrap();
        assert!(
            (obj - expected_obj).abs() <= 1e-8 * expected_obj.abs().max(1e-10),
            "{source}: obj={obj} expected={expected_obj}"
        );
        if expected_x.is_finite() {
            let x = s["primal"][1].as_f64().unwrap();
            assert!((x - expected_x).abs() < 1e-7, "{source}: x={x}");
        }
    }
    // An ultra-flat plateau must never be confirmed at an inaccurate point.
    let plateau = run_with(
        "variables x,z; x.lo=-100; x.up=100; equation f; f.. z=e=1e-150*sqr(x-10);
         model m/all/; solve m using qcp min z;",
    );
    let s = &plateau["solves"][0];
    let x = s["primal"][1].as_f64().unwrap_or(f64::NAN);
    assert!(
        s["model_status"] != 2 || (x - 10.).abs() < 1e-5,
        "plateau confirmed wrong point x={x}: {plateau}"
    );
}

#[test]
fn disconnected_feasible_block_with_quadratic_equality_confirms() {
    if !ready() {
        return;
    }
    // Primal and dual SVM blocks in the same `model / all /` (hw9-1 pattern).
    // Solving primal leaves `defdual` inactive and feasible at zero; solving dual
    // leaves `defobj` inactive and feasible at the previous solution.
    let source = "
        set i /i1*i40/, j /j1*j3/;
        parameter a(i,j), y(i);
        a(i,j) = sin(ord(i)*0.73 + ord(j)*1.31);
        y(i) = -1 + 2$(mod(ord(i), 2) = 0);
        scalar C / 2 /;
        positive variable delta(i), alpha(i);
        variables obj, w(j), gamma, dual_obj, v(j);
        equations defobj, cons(i), defdual, cons_v(j), cons_a, cons_u(i);
        cons(i).. y(i)*(sum(j, a(i,j)*w(j)) - gamma) + delta(i) =g= 1;
        defobj.. obj =e= C*sum(i, delta(i)) + 0.5*sum(j, sqr(w(j)));
        defdual.. dual_obj =e= sum(i, alpha(i)) - 0.5*sum(j, sqr(v(j)));
        cons_v(j).. v(j) =e= sum(i, alpha(i)*y(i)*a(i,j));
        cons_a.. sum(i, y(i)*alpha(i)) =e= 0;
        cons_u(i).. C =g= alpha(i);
        model svm /all/;
        solve svm using qcp minimize obj;
        solve svm using qcp maximize dual_obj;
    ";
    let out = run_with(source);
    let p_solve = &out["solves"][0];
    let d_solve = &out["solves"][1];
    assert_eq!(
        (
            p_solve["model_status"].as_u64(),
            p_solve["solve_status"].as_u64()
        ),
        (Some(2), Some(1)),
        "{p_solve}"
    );
    assert_eq!(
        (
            d_solve["model_status"].as_u64(),
            d_solve["solve_status"].as_u64()
        ),
        (Some(2), Some(1)),
        "{d_solve}"
    );
    let p_obj = p_solve["objective"].as_f64().unwrap();
    let d_obj = d_solve["objective"].as_f64().unwrap();
    assert!((p_obj - d_obj).abs() < 1e-5, "primal={p_obj} dual={d_obj}");

    // If the disconnected inactive block is infeasible (even with tiny residual
    // 1e-10 and zero gradient), neither Clarabel nor auto may confirm optimal.
    for bad in ["bad.. sqr(u) + 1 =e= 0;", "bad.. 1e-10*(sqr(u) + 1) =e= 0;"] {
        let src = format!(
            "variables x, z, u; equations o, bad; o.. z =e= sqr(x - 1); {bad}
             model m /all/; solve m using qcp min z;"
        );
        let c_out = run_with(&src);
        assert!(
            c_out["error"]["kind"] == "SolverError" || c_out["solves"][0]["model_status"] != 2,
            "{bad} (clarabel): {c_out}"
        );
        let a_out = run(&Job {
            source: src,
            ..Job::default()
        });
        assert_ne!(
            a_out["solves"][0]["model_status"], 2,
            "{bad} (auto): {a_out}"
        );
    }
    // Binary-input cancellation mismatch: binary64 evaluates 0.3 - 0.1 - 0.19999999999999998
    // to 0, whereas Clarabel's decimal-rational Poly has minimum +2e-10; Clarabel must refuse.
    let mismatch = run_with(
        "variables x, z, u; equations o, bad; o.. z =e= sqr(x - 1);
         bad.. 1e7*(sqr(u) + 0.3 - 0.1 - 0.19999999999999998) =e= 0;
         model m /all/; solve m using qcp min z;",
    );
    assert!(
        mismatch["error"]["kind"] == "SolverError" || mismatch["solves"][0]["model_status"] != 2,
        "decimal/binary mismatch must not confirm under Clarabel: {mismatch}"
    );

    // Reversed bounds within 1e-9 must never panic in disconnected separation.
    let rev_active = run_with(
        "variables x, z, u, v; x.lo = 1; x.up = 0.9999999999;
         equations o, d; o.. z =e= sqr(x); d.. u =e= sqr(v);
         model m /all/; solve m using qcp min z;",
    );
    assert!(
        rev_active["solves"][0]["model_status"].is_u64(),
        "{rev_active}"
    );
    let rev_inactive = run_with(
        "variables x, z, u, v; u.lo = 1; u.up = 0.9999999999;
         equations o, d; o.. z =e= sqr(x); d.. u =e= sqr(v);
         model m /all/; solve m using qcp min z;",
    );
    assert!(
        rev_inactive["error"]["kind"] == "SolverError"
            || rev_inactive["solves"][0]["model_status"].is_u64(),
        "{rev_inactive}"
    );
}

#[test]
fn tiny_gap_and_open_side_duals_are_verified_rationally() {
    if !ready() {
        return;
    }
    use super::{Model, clock, limits_of};
    use crate::algebra::Step::{Binary as B, Column as C, Function as F, Number as N};
    use crate::arithmetic::Op::{Add, Mul, Sub};
    use crate::ast::Solve;
    use crate::generate::{Column, Problem, Row};

    let col = |name: &str, lo, up| Column {
        name: name.into(),
        lo,
        up,
        ..Column::default()
    };
    let row = |name: &str, sense: &'static str, expr: Vec<crate::algebra::Step>| Row {
        name: name.into(),
        key: Vec::new(),
        sense,
        folded: expr.clone(),
        expression: expr,
        level_shift: 0.,
        affine: None,
        rhs: 0.,
        line: 1,
        pair: None,
    };
    let s = Solve {
        name: "m".into(),
        kind: "qcp".into(),
        maximize: false,
        objective: "z".into(),
        line: 1,
    };
    let (inf, ninf) = (f64::INFINITY, f64::NEG_INFINITY);

    // 1) z =e= 1 + 1e-60*sqr(x - 10) on [-100, 100]: float obj(0) == 1.0 == lb,
    //    but exact rational gap at x=0 is 1e-58 and must be refuted even with optca=1e-9.
    let mut p_tiny = Problem {
        cols: vec![col("z", ninf, inf), col("x", -100., 100.)],
        rows: vec![row(
            "o",
            "e",
            vec![
                C(0),
                N(1.),
                N(1e-60),
                C(1),
                N(10.),
                B(Sub),
                F("sqr"),
                B(Mul),
                B(Add),
                B(Sub),
            ],
        )],
        ..Problem::default()
    };
    p_tiny.options.insert("optca".into(), 1e-9);
    let m_tiny = Model::new(&p_tiny, &s, limits_of(&p_tiny, &s).unwrap().unwrap()).unwrap();
    let clk = clock(&p_tiny);
    assert!(m_tiny.refuted(&[1., 0.], &[], &s, &clk).is_some());
    assert!(m_tiny.refuted(&[1., 10.], &[], &s, &clk).is_none());
    let out_tiny = run_with(
        "variables x, z; x.lo=-100; x.up=100; equation o; o.. z =e= 1 + 1e-60*sqr(x - 10);
         model m /all/; solve m using qcp min z;",
    );
    let st = &out_tiny["solves"][0];
    assert_eq!(st["model_status"], 2, "{out_tiny}");
    assert!(
        (st["primal"][1].as_f64().unwrap() - 10.).abs() < 1e-6,
        "{out_tiny}"
    );

    // 2) min x - 1.000000000000001*y + sqr(w) s.t. x - y = 0, y <= 1e13 (free cols):
    //    at 0, prices (-1, 0) leave adverse slope -1e-15 on open column y while true
    //    optimum is -0.01 at x=y=1e13. Must refute 0 and confirm true optimum.
    let p_open = Problem {
        cols: vec![
            col("z", ninf, inf),
            col("x", ninf, inf),
            col("y", ninf, inf),
            col("w", ninf, inf),
        ],
        rows: vec![
            row(
                "o",
                "e",
                vec![
                    C(0),
                    C(1),
                    N(1.000000000000001),
                    C(2),
                    B(Mul),
                    B(Sub),
                    C(3),
                    F("sqr"),
                    B(Add),
                    B(Sub),
                ],
            ),
            row("eq1", "e", vec![C(1), C(2), B(Sub)]),
            row("lim", "l", vec![C(2), N(1e13), B(Sub)]),
        ],
        ..Problem::default()
    };
    let m_open = Model::new(&p_open, &s, limits_of(&p_open, &s).unwrap().unwrap()).unwrap();
    let clk = clock(&p_open);
    for bad_prices in [&[-1., 0.][..], &[-1.000000000000001, 0.][..]] {
        assert!(
            m_open
                .refuted(&[0., 0., 0., 0.], bad_prices, &s, &clk)
                .is_some()
        );
    }
    assert!(
        m_open
            .refuted(&[-0.01, 1e13, 1e13, 0.], &[-1., 1e-15], &s, &clk)
            .is_none()
    );
    let sol_open = super::solve(&p_open, &s).unwrap();
    assert!(
        sol_open.model_status != 2 || (sol_open.objective.unwrap_or(0.) + 0.01).abs() < 1e-4,
        "must not confirm wrong objective at 0: {sol_open:?}"
    );

    // 3) z =e= 1 + sqr(1e-200*(x - 10)): exact gap at x=0 is 1e-398, which
    //    underflows to 0.0 in f64; must still refute x=0 in exact Q.
    let p_under = Problem {
        cols: vec![col("z", ninf, inf), col("x", -100., 100.)],
        rows: vec![row(
            "o",
            "e",
            vec![
                C(0),
                N(1.),
                N(1e-200),
                C(1),
                N(10.),
                B(Sub),
                B(Mul),
                F("sqr"),
                B(Add),
                B(Sub),
            ],
        )],
        ..Problem::default()
    };
    let m_under = Model::new(&p_under, &s, limits_of(&p_under, &s).unwrap().unwrap()).unwrap();
    let clk = clock(&p_under);
    assert!(
        m_under.refuted(&[1., 0.], &[], &s, &clk).is_some(),
        "must refute x=0 on 1 + sqr(1e-200*(x-10))"
    );
    let out_under = run_with(
        "variables x, z; x.lo=-100; x.up=100; equation o; o.. z =e= 1 + sqr(1e-200*(x - 10));
         model m /all/; solve m using qcp min z;",
    );
    let su = &out_under["solves"][0];
    let xu = su["primal"][1].as_f64().unwrap_or(f64::NAN);
    assert!(
        out_under["error"]["kind"] == "SolverError"
            || su["model_status"] != 2
            || (xu - 10.).abs() < 1e-5,
        "must not confirm wrong point on underflowed objective: {out_under}"
    );

    // 4) Coupled QPs with > 64 free columns (80-var coupled chain & 80-period
    //    inventory): exact rational open-side cancellation must confirm (2, 1) under Clarabel.
    for src in [
        "set t /t1*t80/;
         variables x(t), z;
         equations o;
         o.. z =e= sqr(x('t1') - 3) + sum(t$(ord(t) > 1), sqr(x(t) - x(t-1) - 0.1));
         model m /all/; solve m using qcp min z;",
        "set t /t1*t80/;
         variables inv(t), prod(t), z;
         equations o, bal(t);
         bal(t).. inv(t) =e= inv(t-1) + prod(t) - 1;
         o.. z =e= sum(t, sqr(prod(t)) + 0.5*sqr(inv(t)));
         model m /all/; solve m using qcp min z;",
    ] {
        let out = run_with(src);
        let sc = &out["solves"][0];
        assert_eq!(sc["model_status"], 2, "{src}: {out}");
        assert_eq!(sc["solve_status"], 1, "{src}: {out}");
    }
}

#[test]
fn large_sparse_convex_qcp_confirms_via_clarabel_under_auto_and_rejects_nonconvex() {
    if !ready() {
        return;
    }
    // 600-row sparse convex SVM QCP (> 500 rows): auto routes to Clarabel and confirms (2, 1).
    let convex_src = "
        set i /i1*i600/, j /j1*j5/;
        parameter a(i,j), y(i);
        a(i,j) = sin(ord(i)*0.73 + ord(j)*1.31);
        y(i) = -1 + 2$(mod(ord(i), 2) = 0);
        positive variable delta(i);
        variables obj, w(j), gamma;
        equations defobj, cons(i);
        cons(i).. y(i)*(sum(j, a(i,j)*w(j)) - gamma) + delta(i) =g= 1;
        defobj.. obj =e= 10*sum(i, delta(i)) + 0.5*sum(j, sqr(w(j)));
        model m /all/;
        solve m using qcp minimize obj;
    ";
    let out = run(&Job {
        source: convex_src.into(),
        ..Job::default()
    });
    let s = &out["solves"][0];
    assert_eq!(s["solver"], "clarabel", "{out}");
    assert_eq!(s["model_status"], 2, "{out}");
    assert_eq!(s["solve_status"], 1, "{out}");
    let obj = s["objective"].as_f64().unwrap();
    assert!(obj > 5000. && obj < 7000., "unexpected obj={obj}");

    // A large (> 500 rows) nonconvex QCP must NOT be confirmed by Clarabel;
    // under auto it falls back cleanly to IPOPT.
    if opengams_native::nonlinear::available() {
        let nonconvex_src = "
            set i /i1*i510/;
            variables x(i), z;
            x.lo(i) = -1; x.up(i) = 1;
            equations defobj, bound(i);
            bound(i).. x(i) =l= 1;
            defobj.. z =e= x('i1')*x('i2') + sum(i, 0.01*sqr(x(i)));
            model m /all/;
            solve m using qcp minimize z;
        ";
        let out = run(&Job {
            source: nonconvex_src.into(),
            ..Job::default()
        });
        let s = &out["solves"][0];
        assert_ne!(s["solver"], "clarabel", "{out}");
        assert_eq!(s["model_status"], 2, "{out}");
        assert!(
            (s["objective"].as_f64().unwrap() + 0.98).abs() < 1e-4,
            "{out}"
        );
    }
}
