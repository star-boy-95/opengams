//! Exercise the built-in nonlinear search, its stationarity checks and its refusal paths.
use super::*;
use crate::algebra::{Step::*, fold};
use crate::arithmetic::Op;

fn problem(expression: Vec<crate::algebra::Step>) -> Problem {
    let (affine, folded) = fold(&expression, 1).unwrap();
    let cols = ["z", "x", "y"]
        .into_iter()
        .map(|name| crate::generate::Column {
            name: name.into(),
            key: vec![],
            lo: f64::NEG_INFINITY,
            up: f64::INFINITY,
            initial: 0.,
            integer: false,
        })
        .collect();
    Problem {
        cols,
        rows: vec![Row {
            name: "f".into(),
            key: vec![],
            sense: "e",
            expression,
            folded,
            affine,
            rhs: 0.,
            level_shift: 0.,
            line: 1,
            pair: None,
        }],
        ..Default::default()
    }
}

fn clock() -> Clock {
    Clock {
        started: Instant::now(),
        seconds: 60.,
    }
}

#[test]
fn objective_elimination_and_active_price() {
    let mut p = problem(vec![Column(0), Column(1), Function("sqr"), Binary(Op::Sub)]);
    let expression = vec![Column(1), Number(2.), Binary(Op::Sub)];
    let (affine, folded) = fold(&expression, 1).unwrap();
    p.rows.push(Row {
        name: "demand".into(),
        sense: "g",
        rhs: 2.,
        expression,
        affine,
        folded,
        ..p.rows[0].clone()
    });
    let mut model = Model::new(&p, false);
    let point = model.run(&clock(), 1000).unwrap();
    assert_eq!(point.interrupt, None);
    assert!(point.iterations > 0);
    assert_eq!(point.inner, Stop::Converged);
    assert!(point.norm < TOL);
    assert!((point.x[1] - 2.).abs() < TOL);
    assert!((point.x[0] - 4.).abs() < 5. * TOL);
    assert_eq!(model.duals()[0], 1.);
    assert!((model.duals()[1] - 4.).abs() < 1e-4);
}

#[test]
fn follows_descent_between_diagonals() {
    let mut p = problem(vec![
        Column(0),
        Column(2),
        Number(2.),
        Column(1),
        Binary(Op::Mul),
        Binary(Op::Sub),
        Function("sqr"),
        Number(0.1),
        Column(1),
        Function("sqr"),
        Binary(Op::Mul),
        Binary(Op::Sub),
        Binary(Op::Sub),
    ]);
    for c in &mut p.cols[1..] {
        c.lo = -1.;
        c.up = 1.;
    }
    let mut model = Model::new(&p, false);
    let point = model.run(&clock(), 1000).unwrap();
    assert!(point.x[0] < -1e-6);
}

#[test]
fn singular_starts_are_repaired_before_the_first_iteration() {
    let mut p = problem(vec![Column(0), Column(1), Function("log"), Binary(Op::Sub)]);
    p.cols[1].lo = 0.;
    let mut model = Model::new(&p, true);
    let point = model.run(&clock(), 0).unwrap();
    assert_eq!(point.interrupt, Some(Stop::Limit));
    assert_eq!(point.iterations, 0);
    assert_eq!(point.x[1], 1.);
}

fn solve_source(source: &str) -> serde_json::Value {
    let out = crate::run(&crate::Job {
        source: source.into(),
        options: crate::Options {
            solver: Some("auglag".into()),
            ..Default::default()
        },
    });
    assert!(out["solves"][0].is_object(), "{out}");
    assert_eq!(out["solves"][0]["solver"], "auglag", "{out}");
    out
}

#[test]
fn explicit_request_checks_levels_marginals_and_bounds() {
    if !opengams_native::precise::available() {
        return;
    }
    for (kind, sense, sign) in [("nlp", "min", 1.), ("qcp", "max", -1.), ("dnlp", "min", 1.)] {
        let out = solve_source(&format!(
            "variables x,z; x.up=2; equation f; f.. 2*z=e={sign}*sqr(x-3); model m/all/; solve m using {kind} {sense} z;"
        ));
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{out}");
        assert_eq!(r["solve_status"], 1);
        assert_eq!(r["primal"][1], 2.);
        assert_eq!(r["objective"], 0.5 * sign);
        assert_eq!(r["duals"][0], 0.5);
        assert_eq!(r["reduced_costs"][1], -sign);
        assert_eq!(r["equation_levels"][0], 0.);
    }
}

#[test]
fn interrupted_search_returns_its_iterate_and_no_optimum() {
    if !opengams_native::precise::available() {
        return;
    }
    for (option, status) in [("iterlim", 2), ("reslim", 3)] {
        let out = solve_source(&format!(
            "variables x,z; x.l=1; equation f; f.. z=e=sqr(x-3); model m/all/; m.{option}=0; solve m using nlp min z;"
        ));
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 7, "{out}");
        assert_eq!(r["solve_status"], status);
        assert_eq!(r["primal"][1], 1.);
        assert_eq!(r["objective"], 4.);
        assert_eq!(out["state"]["models"]["m"]["results"]["iterusd"], 0.);
    }
}

#[test]
fn a_lost_linear_coefficient_blocks_both_verdicts() {
    if !opengams_native::precise::available() {
        return;
    }
    for rhs in ["((1e16+1)-1e16)*(1-x)", "3+3*((1e16+1)-1e16)*(1-x)"] {
        let out = solve_source(&format!(
            "variable x; x.up=1; equation e; e..x=g={rhs}; model m/all/; solve m using nlp min x;"
        ));
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 6, "{out}");
        assert_eq!(r["solve_status"], 4);
    }
}

#[test]
fn undefined_free_rows_are_evaluation_failures() {
    if !opengams_native::precise::available() {
        return;
    }
    let out = solve_source(
        "Variable x; x.l=-1; Equations e,f; e..x=e=1; f..log(-x)=n=0; Model m/all/; Solve m using nlp min x;",
    );
    let r = &out["solves"][0];
    assert_eq!(r["model_status"], 12, "{out}");
    assert_eq!(r["solve_status"], 5);
    assert!(r["primal"].as_array().unwrap().is_empty());
}

#[test]
fn large_fixed_terms_leave_small_balances_intact() {
    if !opengams_native::precise::available() {
        return;
    }
    let out = solve_source(
        "positive variable x; variables y,z; y.fx=1e16; equations b,o; b..y-x=e=1e16-1; o..z=e=x; model m/all/; solve m using nlp min z;",
    );
    let r = &out["solves"][0];
    assert_eq!(r["model_status"], 2, "{out}");
    assert_eq!(r["primal"][1], 1e16);
    assert_eq!(r["primal"][2], 1.);
    assert_eq!(r["objective"], 1.);
    assert_eq!(r["equation_levels"][0], 1e16);
    assert!((r["duals"][0].as_f64().unwrap() + 1.).abs() < 1e-6);
}

#[test]
fn correct_an_expensive_balance_before_pricing_it() {
    if !opengams_native::precise::available() {
        return;
    }
    let out = solve_source(
        "variables x,y,z; equations o,b,c; o..z=e=100*(10001*x+y+sqr(x)); b..x+y=e=1; c..x=g=0; y.l=1; y.lo=0; model m/all/; solve m using nlp min z;",
    );
    let r = &out["solves"][0];
    assert_eq!(r["model_status"], 2, "{out}");
    assert_eq!(r["objective"], 100.);
    assert!((r["duals"][2].as_f64().unwrap() - 1e6).abs() < 1e-6);
}

#[test]
fn small_demand_is_not_a_free_relaxation() {
    if !opengams_native::precise::available() {
        return;
    }
    let out = solve_source(
        "positive variables x,y,d; variable z; equations o,b; o..z=e=1e9*(x+y+(sqr(x)+2*sqr(y))/1e-6); b..d=l=x+y; d.fx=1e-6; x.lo=1e-10; y.lo=1e-10; x.l=4e-7; y.l=6e-7; option iterlim=250; model m/all/; solve m using nlp min z;",
    );
    let r = &out["solves"][0];
    assert_eq!(r["model_status"], 2, "{out}");
    assert!((r["objective"].as_f64().unwrap() - 5000. / 3.).abs() < 1e-8);
    assert_eq!(out["state"]["models"]["m"]["results"]["iterusd"], 72.);
}

#[test]
fn rescale_nonlinear_balances_then_recheck_in_original_units() {
    if !opengams_native::precise::available() {
        return;
    }
    let out = solve_source(
        "positive variables x,y,d; variable z; equations o,b,p; o..z=e=1e9*(x+y+(sqr(x)+2*sqr(y))/1e-6); b..x+sqr(x)+y-d=g=0; p..d=e=1e-6; x.l=4e-7; y.l=6e-7; option iterlim=250; model m/all/; solve m using nlp min z;",
    );
    let r = &out["solves"][0];
    assert_eq!(r["model_status"], 2, "{out}");
    // The optimum to all digits, computed with 40 digits from its conditions.
    assert!((r["objective"].as_f64().unwrap() - 1666.6656296298765).abs() < 1e-9);
    assert_eq!(out["state"]["models"]["m"]["results"]["iterusd"], 76.);
}

#[test]
fn joint_moves_restore_a_linked_balance() {
    if !opengams_native::precise::available() {
        return;
    }
    let mut p = problem(vec![
        Column(0),
        Column(1),
        Function("sqr"),
        Column(2),
        Function("sqr"),
        Binary(Op::Add),
        Binary(Op::Sub),
    ]);
    let expression = vec![
        Column(1),
        Column(2),
        Binary(Op::Add),
        Number(1.),
        Binary(Op::Sub),
    ];
    let (affine, folded) = fold(&expression, 1).unwrap();
    p.rows.push(Row {
        name: "balance".into(),
        rhs: 1.,
        expression,
        affine,
        folded,
        ..p.rows[0].clone()
    });
    let m = Model::new(&p, false);
    for (x, expected) in [([1., 0., 1.], false), ([0.5, 0.5, 0.5], true)] {
        let d = vec![(1, 1.), (2, -1.)];
        assert_eq!(m.joint(&x, &[(1, 1.)], d, &clock()), Some(expected));
    }
}

#[test]
fn a_step_ending_one_float_short_can_reach_a_strictly_active_corner() {
    if !opengams_native::precise::available() {
        return;
    }
    let out = solve_source(
        "variables x,y,z; equation f;
        f.. z=e=sqr(x)+sqr(y)-max(0,4*x*y);
        x.lo=-1; y.lo=-1; x.up=1; y.up=1;
        model m/all/; solve m using dnlp minimizing z;",
    );
    let s = &out["solves"][0];
    assert_eq!(s["model_status"], 2, "{s}");
    assert_eq!(s["objective"], -2.0, "{s}");
    assert_eq!(s["primal"][1].as_f64().unwrap().abs(), 1.0, "{s}");
    assert_eq!(s["primal"][2], s["primal"][1], "{s}");
}

#[test]
fn a_nearby_bound_is_not_active_when_descent_leads_away() {
    let mut p = problem(vec![Column(0), Column(1), Function("sqr"), Binary(Op::Sub)]);
    p.cols[1].lo = -1.;
    p.cols[1].up = 1.;
    let mut x = [0., (-1.0f64).next_up(), 0.];
    let before = x;
    Model::new(&p, false).finish_box_step(&mut x);
    assert_eq!(x, before);
    Model::new(&p, true).finish_box_step(&mut x);
    assert_eq!(x[1], -1.);
}

#[test]
fn a_decimal_zero_eigenvalue_is_distinct_from_a_negative_direction() {
    if !opengams_native::precise::available() {
        return;
    }
    // At 1/10 the all-ones vector is in the null space. A larger
    // coupling makes this direction negative even though all axes pass.
    for (weight, expected) in [("0.1", true), ("0.10000000000000002", false)] {
        let out = solve_source(&format!(
            "set i/i1*i11/; alias(i,j); variables x(i),z; equation f;
            f.. z=e=0.5*sum(i,sqr(x(i)))-{weight}*sum((i,j)$(ord(i)<ord(j)),x(i)*x(j));
            model m/all/; solve m using qcp minimizing z;"
        ));
        let s = &out["solves"][0];
        assert_eq!(s["model_status"] == 2, expected, "{s}");
    }
}

#[test]
fn a_mixed_saddle_above_the_pair_search_limit_leads_to_a_minimum() {
    if !opengams_native::precise::available() {
        return;
    }
    for (n, term, value) in [
        (17, "3*x('i1')*x('i2')", -1.),
        (34, "3*x('i33')*x('i34')", -1.),
        (
            17,
            "1.5*(x('i1')*x('i2') + x('i2')*x('i3') + x('i1')*x('i3'))",
            -1.5,
        ),
        (17, "2*x('i1')*x('i2')", 0.),
        (64, "x('i1')*x('i2')", 0.),
    ] {
        let out = solve_source(&format!(
            "set i/i1*i{n}/; variables z,x(i);
            x.lo(i)=-1; x.up(i)=1; equation f;
            f.. z=e=sum(i,sqr(x(i)))-{term}; model m/all/;
            solve m using nlp minimizing z;"
        ));
        let s = &out["solves"][0];
        assert_eq!(s["model_status"], 2, "{s}");
        assert_eq!(s["solve_status"], 1, "{s}");
        assert!((number(&s["objective"]) - value).abs() < 1e-9, "{s}");
    }
}

#[test]
fn curvature_rules_out_saddles_and_unpriced_flat_axes() {
    if !opengams_native::precise::available() {
        return;
    }
    for (factor, pass) in [(1., true), (-1., false), (0., false)] {
        let p = problem(vec![
            Column(0),
            Column(1),
            Function("sqr"),
            Number(factor),
            Column(2),
            Function("sqr"),
            Binary(Op::Mul),
            Binary(Op::Add),
            Binary(Op::Sub),
        ]);
        let m = Model::new(&p, false);
        assert_eq!(m.curvature(&[0., 0., 0.], &clock(), 1), Some(pass));
    }
}

#[test]
fn corroboration_must_fit_the_remaining_budget() {
    if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
        return;
    }
    for limit in [3, 200] {
        let out = solve_source(&format!(
            "positive variable x; variable z; equations o,b; o..z=e=log(x); b..x=l=1e6; x.l=1e6; model m/all/; m.iterlim={limit}; solve m using nlp max z;"
        ));
        let r = &out["solves"][0];
        let used = out["state"]["models"]["m"]["results"]["iterusd"]
            .as_f64()
            .unwrap();
        assert!(used <= f64::from(limit));
        if limit == 3 {
            assert_eq!(r["model_status"], 7, "{out}");
        } else {
            assert_eq!(r["model_status"], 2, "{out}");
            assert!(used > 3.);
            assert_eq!(r["primal"][1], 1e6);
            assert_eq!(r["duals"][1], 1e-6);
        }
    }
}

#[test]
fn divergence_needs_a_ray_in_the_model_as_written() {
    if !opengams_native::precise::available() {
        return;
    }
    for expr in ["x", "sqrt(x)", "sqr(x)", "abs(x)"] {
        let out = solve_source(&format!(
            "positive variable x; x.l=1; variable z; equation e; e.. z=e={expr}; model m/all/; solve m using nlp max z;"
        ));
        assert_eq!(out["solves"][0]["model_status"], 3, "{expr} {out}");
    }
    for expr in ["x/(1+x)", "sqrt(x)-1e-6*x", "x-exp(x/1e18)"] {
        let out = solve_source(&format!(
            "positive variable x; x.l=1; variable z; equation e; e.. z=e={expr}; model m/all/; solve m using nlp max z;"
        ));
        assert_ne!(out["solves"][0]["model_status"], 3, "{expr} {out}");
    }
}

#[test]
fn a_point_near_zero_moves_to_the_optimum_of_the_exact_search() {
    if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
        return;
    }
    let out = solve_source(
        "positive variables x,y; variable z; equations o,b; o..z=e=1e9*(x+y+(sqr(x)+2*sqr(y))/1e-6); b..sqr(0.4*sqrt(x)+0.6*sqrt(y))-1e-6=g=0; x.l=4e-7; y.l=6e-7; option iterlim=250; model m/all/; solve m using nlp min z;",
    );
    // The built-in solver ends at x = y = 0, which violates b by 1e-6.
    let r = &out["solves"][0];
    assert_eq!(r["model_status"], 2, "{out}");
    let cost = r["objective"].as_f64().unwrap();
    assert!((cost / 4991.334 - 1.).abs() < 1e-6, "{out}");
}

#[test]
fn repeated_columns_accumulate_their_slope_before_unit_conversion() {
    if !opengams_native::precise::available() {
        return;
    }
    let out = solve_source(
        "positive variables x,y; variable z; equations o,b; o..z=e=1e9*(x+y+(sqr(x)+2*sqr(y))/1e-6); b..x+sqr(x)+y-1e-6=g=0; x.l=4e-7; y.l=6e-7; option iterlim=250; model m/all/; solve m using nlp min z;",
    );
    let r = &out["solves"][0];
    assert_eq!(r["model_status"], 2, "{out}");
    // Both columns are inside their bounds, so at the optimum these are 0.
    assert!((r["objective"].as_f64().unwrap() - 1666.6656296298765).abs() < 1e-9);
    assert!(r["reduced_costs"][1].as_f64().unwrap().abs() < 1e-4);
    assert!(r["reduced_costs"][2].as_f64().unwrap().abs() < 1e-4);
}

#[test]
fn cancellation_cannot_hide_a_small_nonlinear_term_at_the_probe() {
    if !opengams_native::precise::available() {
        return;
    }
    for expr in [
        "sqr(1e-5*x)+1e16-1e16",
        "cos(sqr(1e-5*x)+1e16-1e16)",
        "sqr(sqr(1e-5*x)+1e16-1e16)",
    ] {
        let out = solve_source(&format!(
            "variables x,z; equation f; f..z=e={expr}; model m/all/; solve m using nlp min z;"
        ));
        assert_eq!(out["solves"][0]["model_status"], 7, "{out}");
        assert_eq!(out["solves"][0]["solve_status"], 4);
    }
    let out = solve_source(
        "variables x,z; equation f; f..z=e=sqr(x)+(1e16-1e16); model m/all/; solve m using nlp min z;",
    );
    assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
}

#[test]
fn lost_smooth_coefficient_at_a_zero_multiplier_refutes_either_claim() {
    if !opengams_native::precise::available() {
        return;
    }
    for sine in [true, false] {
        let mut p = problem(vec![
            Column(0),
            Column(1),
            Number(1.),
            Binary(Op::Sub),
            Number(-0.5),
            Number(1e16),
            Number(0.5),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
            Binary(Op::Add),
            Number(1.),
            Number(if sine { 0.2 } else { 0. }),
            SmoothMin(sine),
            Binary(Op::Mul),
            Column(1),
            Number(1.),
            Binary(Op::Sub),
            Function("sqr"),
            Binary(Op::Add),
            Binary(Op::Sub),
        ]);
        p.cols[1].lo = 1.;
        p.cols[1].up = 2.;
        p.cols[1].initial = 1.;
        let x = [0., 1., 0.];
        assert!(verify::supports(&p, &x));
        for local in [true, false] {
            assert!(!verify::unchanged(&p, &x, local, 1).unwrap());
        }
    }
}

#[test]
fn independent_confirmation_preserves_a_small_near_bound_allocation() {
    if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
        return;
    }
    let out = solve_source(
        "positive variables x,y,d; variable z; equations o,b,p; o..z=e=1e6*(x+y+(sqr(x)+2*sqr(y))/0.0001); b..x+y=e=d; p..d=e=0.0001; x.lo=1e-8; y.lo=1e-8; x.l=4e-5; y.l=6e-5; option iterlim=250; model m/all/; solve m using nlp min z;",
    );
    let r = &out["solves"][0];
    assert_eq!(r["model_status"], 2, "{out}");
    assert!((r["objective"].as_f64().unwrap() - 500. / 3.).abs() < 1e-8);
    assert!((r["primal"][1].as_f64().unwrap() - 2e-4 / 3.).abs() < 1e-11);
    assert_eq!(r["primal"][3], 0.0001);
    assert!((r["duals"][1].as_f64().unwrap() - 7e6 / 3.).abs() < 0.1);
}

#[test]
fn solver_centering_ignores_scaled_constants_in_reported_levels() {
    let mut p = problem(vec![
        Column(0),
        Number(2.),
        Column(1),
        Function("sqr"),
        Number(3.),
        Binary(Op::Add),
        Binary(Op::Mul),
        Binary(Op::Sub),
    ]);
    let r = &mut p.rows[0];
    r.level_shift = -6.;
    assert_eq!(units::solver_shift(r), Some(0.));
    assert_eq!(r.level_shift, -6.);
}

#[test]
fn a_tiny_objective_is_confirmed_within_the_limit_on_iterations() {
    if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
        return;
    }
    for limit in [20, 40] {
        let out = solve_source(&format!(
            "positive variable x; variable z; equations o,b; o..z=e=1e-4*log(x); b..x=l=10; x.l=10; option iterlim={limit}; model m/all/; solve m using nlp max z;"
        ));
        assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
        assert!(
            out["state"]["models"]["m"]["results"]["iterusd"]
                .as_f64()
                .unwrap()
                <= f64::from(limit)
        );
    }
}

#[test]
fn repeated_nonlinear_coefficients_must_survive_collection() {
    if !opengams_native::precise::available() {
        return;
    }
    for expr in [
        "1e16*sqr(x)+sqr(x)-1e16*sqr(x)",
        "1e16*sqr(x)+sqr(2*x)/4-1e16*sqr(x)",
        "1e16*(x*x)+power(x,2)-1e16*(x*x)",
        "sqr(1e16*sin(x)+sin(x)-1e16*sin(x))",
        "sqr(1e-5*x)*(1e16+1-1e16)",
    ] {
        let out = solve_source(&format!(
            "variables x,z; equation f; f..z=e={expr}; x.lo=-1e-4; x.up=1e-4; model m/all/; solve m using nlp min z;"
        ));
        assert_eq!(out["solves"][0]["model_status"], 7, "{out}");
        assert_eq!(out["solves"][0]["solve_status"], 4);
    }
    // IPOPT sees x*x as a term of its own beside the squares.
    if opengams_native::nonlinear::available() {
        let out = solve_source(
            "variables x,z; equation f; f..z=e=1e16*sqr(x)+x*x-1e16*sqr(x); x.lo=-1e-4; x.up=1e-4; model m/all/; solve m using nlp min z;",
        );
        assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
    }
    let out = solve_source(
        "variables x,z; equation f; f.. z=e=1e16*sqr(x)-1e16*sqr(x)+sqr(x); x.lo=-1e-4; x.up=1e-4; model m/all/; solve m using nlp min z;",
    );
    assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
}

#[test]
fn large_intermediate_products_retain_math_library_uncertainty() {
    if !opengams_native::precise::available() {
        return;
    }
    let out = solve_source(
        "variables x,z; equation f; f..z=e=1e16*sin(x)-1e16*sin(x)+sin(x); x.lo=-1e-4; x.up=1e-4; model m/all/; solve m using nlp min z;",
    );
    // The wider interval cannot establish feasibility, while MPFR
    // does not show a violation. Neither verdict is justified.
    assert_eq!(out["solves"][0]["model_status"], 7, "{out}");
    assert_eq!(out["solves"][0]["solve_status"], 4);
}

#[test]
fn better_point_at_the_iteration_limit_is_not_yet_a_minimum() {
    if !opengams_native::precise::available() {
        return;
    }
    // The automatic route may already have spent six iterations in
    // another backend. Exercise both full and remaining budgets.
    for (limit, expected) in [
        (9, -0.00020241287538113513),
        (15, -0.006489675107578273),
        (19, -0.006591796874998987),
        (20, -0.006591796875),
        (25, -0.006591796875),
        (26, -0.006591796875),
        (40, -0.006591796875),
    ] {
        let out = solve_source(&format!(
            "variables x,y,z; equation e; e.. z=e=sqr(y-power(x,3))+power(x,6)*(sqr(x)-0.5); option iterlim={limit}; model m/all/; solve m using nlp min z;"
        ));
        let r = &out["solves"][0];
        let (ms, ss) = if limit < 20 { (7, 2) } else { (2, 1) };
        assert_eq!(r["model_status"], ms, "{out}");
        assert_eq!(r["solve_status"], ss);
        assert_eq!(
            out["state"]["models"]["m"]["results"]["iterusd"],
            f64::from(limit.min(20))
        );
        let f = r["objective"].as_f64().unwrap();
        let x = r["primal"][2].as_f64().unwrap();
        let y = r["primal"][1].as_f64().unwrap();
        assert!((f - expected).abs() < 1e-12);
        assert!((f - ((y - x.powi(3)).powi(2) + x.powi(6) * (x * x - 0.5))).abs() < 1e-15);
    }
}

#[test]
fn positive_diagonals_do_not_mask_a_late_downhill_axis() {
    if !opengams_native::precise::available() {
        return;
    }
    for (term, status) in [("-2*sqr(x('i40'))", 7), ("+2*sqr(x('i40'))", 2)] {
        let out = solve_source(&format!(
            "Set i /i1*i40/; Variable x(i),z; Equation f; f.. z=e=sum(i, sqr(x(i))){term}; Model m/all/; Solve m using NLP minimizing z;"
        ));
        assert_eq!(out["solves"][0]["model_status"], status, "{term}");
    }
}

/// A negative zero is written as EPS.
fn number(value: &serde_json::Value) -> f64 {
    value.as_f64().unwrap_or_else(|| {
        assert_eq!(value, "EPS");
        0.
    })
}

fn statuses(source: &str) -> [u64; 2] {
    let out = solve_source(source);
    let result = &out["solves"][0];
    ["model_status", "solve_status"].map(|k| result[k].as_u64().unwrap())
}

#[test]
fn constraints_and_flat_hessians_do_not_hide_a_saddle() {
    if !opengams_native::precise::available() {
        return;
    }
    let model = |objective: &str, row: &str| {
        let out = solve_source(&format!(
            "set i/i1*i17/; variables x(i),z; equations f,g; x.lo(i)=-1; x.up(i)=1;
             f.. z=e={objective}; g.. {row}; model m/all/; solve m using nlp min z;"
        ));
        let r = &out["solves"][0];
        let value = (number(&r["objective"]) * 1e8).round() / 1e8;
        (r["model_status"] == 2, value)
    };
    let slack = "x('i1')=l=10";
    let pair = |c: f64| format!("sum(i,sqr(x(i)))-{c}*x('i1')*x('i2')");
    assert_eq!(model(&pair(3.), slack), (true, -1.));
    assert_eq!(model(&pair(1.), slack), (true, 0.));
    // The same saddle is a minimum along an active row.
    assert_eq!(model(&pair(3.), "x('i1')+x('i2')=e=0"), (true, 0.));
    let quartic = |c: f64| format!("sum(i,power(x(i),4))-{c}*sqr(x('i1'))*sqr(x('i2'))");
    // The other columns stay too flat for a proof at the better point.
    assert_eq!(model(&quartic(3.), slack).1, -1.);
    assert_eq!(model(&quartic(1.5), slack), (true, 0.));
}

#[test]
fn a_corner_missed_by_a_rounding_error_is_a_minimum() {
    if !opengams_native::precise::available() {
        return;
    }
    // The search stops at 0.10000000000000003, where the curvature alone
    // would allow a descent.
    for row in ["", "g.. sqr(y)=l=4;"] {
        let equations = if row.is_empty() { "f" } else { "f,g" };
        let found = statuses(&format!(
            "variables x,y,z; equations {equations}; x.lo=0.1; x.up=2; x.l=0.4472135954999579;
             option nlp=auglag; f.. z=e=0.000323*exp(-x)-sqr(y-1); {row}
             model m/all/; solve m using nlp max z;"
        ));
        assert_eq!(found, [2, 1], "{row}");
    }
}

#[test]
fn an_unbounded_objective_needs_a_point_without_violation() {
    if !opengams_native::precise::available() {
        return;
    }
    for (bound, unbounded) in [("-5e-7", false), ("2", true)] {
        let found = statuses(&format!(
            "variables x,y,z; equations o,c; o.. z=e=y; c.. sqr(x)=l={bound};
             model m/all/; solve m using nlp min z;"
        ));
        assert_eq!(found == [3, 1], unbounded, "{bound}: {found:?}");
    }
}

#[test]
fn a_saddle_is_left_for_the_minimum_beside_it() {
    use crate::{Job, run};
    if !opengams_native::precise::available() {
        return;
    }
    // Every start is a stationary point. With the last weight it is also
    // the minimum, in the fourth case only because no column can fall.
    for (term, more, value) in [
        ("sum(i,sqr(x(i)))-3*x('1')*x('2')", "", -1.),
        ("sum(i,sqr(x(i)))-2*x('1')*x('2')", "", 0.),
        ("sum(i,power(x(i),4))-3*sqr(x('1'))*sqr(x('2'))", "", -1.),
        ("sum(i,sqr(x(i)))+3*x('1')*x('2')", "x.lo(i)=0;", 0.),
        ("sum(i,sqr(x(i)))+3*x('1')*x('2')", "x.up(i)=0;", 0.),
        ("sum(i,sqr(x(i)))+3*x('1')*x('2')", "x.lo('1')=0;", -1.),
        (
            "sum(i,sqr(x(i)))-3*x('1')*x('2')",
            "equation g; g..sum(i,x(i))=e=0;",
            -7. / 9.,
        ),
    ] {
        let out = run(&Job {
            source: format!(
                "set i/1*20/; variables x(i),z; equation f; x.lo(i)=-1; x.up(i)=1;
                 f..z=e={term}; {more} model m/all/; option nlp=auglag;
                 solve m using nlp min z;"
            ),
            ..Job::default()
        });
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{term} {more}: {r}");
        let found = number(&r["objective"]);
        assert!((found - value).abs() < 1e-6, "{term} {more}: {found}");
    }
    // Without second derivatives the pair of columns is harder to find.
    for n in [18, 20, 40] {
        let out = solve_source(&format!(
            "set i/1*{n}/; variables x(i),z; equation f; x.lo(i)=-1; x.up(i)=1;
             f..z=e=sum(i,power(x(i),4))-3*sqr(x('5'))*sqr(x('{n}'));
             model m/all/; solve m using nlp min z;"
        ));
        let r = &out["solves"][0];
        assert!(number(&r["objective"]) < -0.999, "{n}: {r}");
    }
    // One bound turns the flat directions, and above 32 of them no pairs
    // were tried. Columns that share a term are tried in any case.
    for (n, bound, i, j) in [(17, 0., 3, 4), (60, -1., 1, 36), (600, 0., 3, 7)] {
        // Without LAPACK, the listing says from 400 variables on that a
        // saddle was not ruled out.
        if n > 400 && !opengams_native::nonlinear::available() {
            continue;
        }
        let out = solve_source(&format!(
            "set i/1*{n}/; variables x(i),z; equation f; x.lo(i)=-1; x.up(i)=1;
             x.lo('{i}')={bound};
             f..z=e=sum(i,power(x(i),4))-3*sqr(x('{i}'))*sqr(x('{j}'));
             model m/all/; solve m using nlp min z;"
        ));
        let r = &out["solves"][0];
        assert!(number(&r["objective"]) < -0.999, "{n}: {r}");
    }
}

#[test]
fn a_pair_is_found_where_the_search_or_the_ranges_hide_it() {
    for (n, rest, best) in [
        // The search ends a little beside the saddle.
        (
            33,
            "x.lo('15')=0; x.l(i)=uniform(-1,1);
             f..z=e=sum(i,power(x(i),4))-2.1*sqr(x('3'))*sqr(x('15')); model m/f/;",
            -0.1,
        ),
        // Columns with ranges of different width, and only x6 = x7 helps.
        (
            33,
            "set low(i)/1,2,4,6,9,15,18,20,25,28,33/; set high(i)/13,21,29/;
             x.lo(low)=0; x.up(high)=0; x.l('4')=0.3; x.l('9')=0.01;
             x.l('24')=0.3; x.l('31')=-0.3;
             f..z=e=sum(i,power(x(i),4))+0.5*sqr(x('9'))*sqr(x('26'))
               -0.5*sqr(x('16'))*sqr(x('18'))-2.1*sqr(x('7'))*sqr(x('6'));
             model m/f/;",
            -0.1,
        ),
        // The product is one of other variables.
        (
            45,
            "g..u=e=sqr(x('2')); h..v=e=sqr(x('1'));
             f..z=e=sum(i,power(x(i),4))-2.5*u*v; model m/f,g,h/;",
            -0.5,
        ),
    ] {
        let out = solve_source(&format!(
            "set i/1*{n}/; variables x(i),u,v,z; equations f,g,h;
             x.lo(i)=-1; x.up(i)=1; {rest} solve m using nlp min z;"
        ));
        let r = &out["solves"][0];
        assert!(number(&r["objective"]) < best + 1e-3, "{rest}: {r}");
    }
}

#[test]
fn a_right_minimum_within_the_tolerances_is_no_saddle() {
    // The point misses the equations by 1e-6, which is worth 5e-6 here.
    let out = solve_source(
        "set i/1*9/; variables x(i),u,v,z; equations f,g,h; x.lo(i)=-1; x.up(i)=1;
         g..u=e=sqr(x('2')); h..v=e=sqr(x('1'));
         f..z=e=sum(i,power(x(i),4))-2.5*u*v; model m/f,g,h/; solve m using nlp min z;",
    );
    let r = &out["solves"][0];
    assert_eq!(r["model_status"], 2, "{r}");
    assert!((number(&r["objective"]) + 0.5).abs() < 1e-4, "{r}");
}

#[test]
fn the_message_names_a_check_for_a_saddle_that_is_not_finished() {
    let solve = |solver: &str, last: &str| {
        let out = crate::run(&crate::Job {
            source: format!(
                "set i/1*2010/; set q(i)/1*4/; variables x(i),z; equation f;
                 x.lo(i)=0; x.up(i)=1; f..z=e=sum(i$(not q(i)),x(i))+{last};
                 model m/f/; solve m using nlp min z;"
            ),
            options: crate::Options {
                solver: Some(solver.into()),
                output: crate::Output::Detailed,
                listing: true,
                ..Default::default()
            },
        });
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{last}: {}", r["report"]);
        let named = |text: &serde_json::Value| {
            let text = text.as_str().unwrap();
            text.contains("saddle") && text.contains("more than 2,000 variables")
        };
        assert_eq!(named(&r["report"]["message"]), named(&out["listing"]));
        named(&out["listing"])
    };
    // IPOPT leaves the saddle, but nobody searches beside this flat minimum.
    let saddle = "sum(q,power(x(q),4))-3*sqr(x('3'))*sqr(x('4'))";
    let flat = "sum(i,sqr(x(i)-x(i++1)))-sum(i$(not q(i)),x(i))+sqr(x('1')-x('3'))*sqr(x('4'))";
    let mut solvers = vec![("auglag", saddle)];
    if opengams_native::nonlinear::available() && opengams_native::precise::available() {
        solvers.push(("ipopt", flat));
    }
    for (solver, open) in solvers {
        assert!(solve(solver, open), "{solver}");
        // A strict minimum needs no search.
        assert!(!solve(solver, "sum(q,sqr(x(q)-0.5))"), "{solver}");
    }
}
