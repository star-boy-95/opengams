//! Check integer search, certified bounds and interrupted nonlinear subproblems.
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
fn affine_models_keep_the_requested_builtin_search() {
    for kind in ["minlp", "miqcp"] {
        let out = run_model(&format!(
            "binary variable b; variable z; equations f, g;
             f.. z=e=2*b; g.. b=g=0.25;
             model m/all/; option {kind}=minlp; solve m using {kind} min z;"
        ));
        let result = &out["solves"][0];
        assert_eq!(result["solver"], "bnb", "{out}");
        assert_eq!(result["type"], kind);
        assert_eq!(result["model_status"], 1);
        assert_eq!(result["objective"], 2.);
    }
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
        if ms == 8 {
            let value = sol["objective"].as_f64().unwrap();
            let lower = sol["best_bound"].as_f64().unwrap();
            assert!(value < -21. && lower < value && lower > -62., "{sol}");
        }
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
    // The incumbent is unchanged when its fixed model supplies prices.
    assert_eq!(sol["duals"], serde_json::json!([1., 0.]), "{sol}");
    assert_eq!(sol["reduced_costs"], serde_json::json!([0., 2.]), "{sol}");
}

#[test]
fn cancellation_at_the_start_prevents_a_definite_claim() {
    if !available() {
        return;
    }
    for (row, status) in [("sqr(x)+1e16-1e16=g=4", 7), ("(1e16+1)-1e16-x=l=0", 6)] {
        let v = run_model(&format!(
            "integer variable n;n.up=2;positive variable x;variable z;
             equations o,c; c..{row};o..z=e=x+sqr(n); model m/all/; solve m using minlp min z;"
        ));
        let sol = &v["solves"][0];
        assert_eq!(sol["model_status"], status, "{sol}");
        assert_eq!(sol["solve_status"], 4, "{sol}");
    }
}

#[test]
fn large_opposite_coordinates_cannot_excuse_an_infeasible_incumbent() {
    if !available() {
        return;
    }
    let out = run_model(
        "variables x,y,z; binary variable b; equations o,e;
         o.. z=e=sqr(b)+sqr(x+y-2)+8*x+8*y;
         e.. 3*x+3*y=g=1.5; model m/all/; m.optca=0; m.optcr=0;
         solve m using miqcp min z;",
    );
    let sol = &out["solves"][0];
    if let Some(value) = sol["objective"].as_f64() {
        assert!(value >= 6.25 - 2e-6, "{sol}");
        let sum = sol["primal"][2].as_f64().unwrap() + sol["primal"][3].as_f64().unwrap();
        assert!(3. * sum >= 1.5 - 1e-6, "{sol}");
    }
    assert!(
        !matches!(sol["model_status"].as_i64(), Some(4 | 10)),
        "{sol}"
    );
}

#[test]
fn branch_and_bound_portfolio() {
    if !available() {
        return;
    }
    let out = run_model(
        "set i /1*5/; parameter s(i) /1 0.09,2 0.04,3 0.16,4 0.05,5 0.02/;
         positive variable w(i); binary variable y(i); variable z;
         equations budget,link(i),few,risk; budget..sum(i,w(i))=e=1;
         link(i)..w(i)=l=y(i); few..sum(i,y(i))=l=2;
         risk..z=e=sum(i,s(i)*sqr(w(i))); model m/all/; solve m using miqcp min z;",
    );
    let sol = &out["solves"][0];
    assert_eq!(sol["model_status"], 1, "{sol}");
    let best = 1. / (1. / 0.04 + 1. / 0.02);
    assert!(
        (sol["objective"].as_f64().unwrap() - best).abs() < 1e-6,
        "{sol}"
    );
    assert!(sol["best_bound"].as_f64().unwrap() <= best + 1e-6, "{sol}");
    assert!(
        out["state"]["models"]["m"]["results"]["nodusd"]
            .as_f64()
            .unwrap()
            > 1.
    );
}

#[test]
fn process_design_and_node_limit() {
    if !available() {
        return;
    }
    let model = "positive variables x1,x2,x3; binary variables y1,y2,y3; variable z;
        x1.up=2; x2.up=2; x3.up=1; equations o,c1,c2,c3,c4,c5,c6;
        o.. z=e=5*y1+6*y2+8*y3+10*x1-7*x3-18*log(x2+1)-19.2*log(x1-x2+1)+10;
        c1.. 0.8*log(x2+1)+0.96*log(x1-x2+1)-0.8*x3=g=0;
        c2.. log(x2+1)+1.2*log(x1-x2+1)-x3-2*y3=g=-2;
        c3.. x2-x1=l=0; c4..x2-2*y1=l=0; c5..x1-x2-2*y2=l=0; c6..y1+y2=l=1;
        model m/all/;";
    for (limits, ms, ss) in [("", 1, 1), ("m.nodlim=1;", 8, 3)] {
        let out = run_model(&format!("{model} {limits} solve m using minlp min z;"));
        let sol = &out["solves"][0];
        assert_eq!(sol["model_status"], ms, "{sol}");
        assert_eq!(sol["solve_status"], ss, "{sol}");
        if ms == 1 {
            assert!(
                (sol["objective"].as_f64().unwrap() - 6.00976).abs() < 1e-5,
                "{sol}"
            );
        } else {
            assert!(sol["best_bound"].as_f64().unwrap() < 6.00976, "{sol}");
            assert!(sol["mip_gap"].as_f64().unwrap() > 0., "{sol}");
        }
    }
}

#[test]
fn free_columns_require_an_exactly_bounded_objective() {
    if !available() {
        return;
    }
    for (expression, status) in [
        ("sqr(b-0.3)+sqr(x-1)+10*x-10*y", 1),
        ("sqr(b)+1000*x-1000.0000000001*y", 8),
    ] {
        let v = run_model(&format!(
            "binary variable b; variables x,y,z; equations o,e;
            o..z=e={expression}; e..x=e=y; model m/all/;
            m.optca=0; m.optcr=0; solve m using miqcp min z;"
        ));
        let sol = &v["solves"][0];
        assert_eq!(sol["model_status"], status, "{sol}");
        if status == 1 {
            assert!((sol["best_bound"].as_f64().unwrap() - 0.09).abs() < 1e-6);
        } else {
            assert!(sol["best_bound"].is_null(), "{sol}");
            assert!(sol["mip_gap"].is_null(), "{sol}");
        }
    }
}

#[test]
fn maximizing_binary_products_respects_capacity() {
    if !available() {
        return;
    }
    let v = run_model(
        "set i /1*6/; binary variable x(i); variable z;
         parameter w(i) /1 2,2 1,3 4,4 3,5 1,6 3/;
         parameter v(i) /1 5,2 3,3 8,4 6,5 2,6 7/; equations c,o;
         c..sum(i,w(i)*x(i))=l=8; o..z=e=sum(i,v(i)*x(i))
         +4*x('1')*x('2')+3*x('2')*x('5')+x('3')*x('6')-5*x('4')*x('6');
         model m/all/; solve m using miqcp max z;",
    );
    let sol = &v["solves"][0];
    assert_eq!(sol["model_status"], 1, "{sol}");
    assert_eq!(sol["objective"], 25.);
    assert!(sol["best_bound"].as_f64().unwrap() >= 25.);
    for item in &sol["primal"].as_array().unwrap()[1..] {
        assert!(item == 0. || item == 1.);
    }
}

#[test]
fn variable_min_and_max_are_checked_on_both_branches() {
    if !available() {
        return;
    }
    for (expression, sense, value) in [
        ("max(x,2*n)+sqr(n-1)", "min", 2.),
        ("min(x,2*n)-sqr(n-1)", "max", 2.),
    ] {
        let out = run_model(&format!(
            "integer variable n;n.up=3;positive variable x;x.up=2;variable z;
             equations o,c; c..x+n=g=3; o..z=e={expression}; model m/all/;
             solve m using minlp {sense} z;"
        ));
        let sol = &out["solves"][0];
        assert!(
            (sol["objective"].as_f64().unwrap() - value).abs() < 1e-6,
            "{sol}"
        );
        assert!(matches!(sol["model_status"].as_i64(), Some(1 | 8)), "{sol}");
    }
}

#[test]
fn independent_affine_direction_needs_a_verified_start_and_an_unbounded_end() {
    if !available() {
        return;
    }
    for (bounds, expression, sense, status) in [
        ("", "y-sqr(n)", "max", 3),
        ("y.lo=1;", "-y+sqr(n+1)", "min", 3),
        ("y.up=3;", "y-sqr(n)", "max", 1),
        ("n.fx=1.5;", "y+sqr(n)", "min", 10),
        ("", "sqr(y)+sqr(n)-y", "min", 1),
    ] {
        let v = run_model(&format!(
            "integer variable n;n.up=10;variables y,z;{bounds}equation o;
            o..z=e={expression};model m/all/;solve m using minlp {sense} z;"
        ));
        let sol = &v["solves"][0];
        assert_eq!(sol["model_status"], status, "{sol}");
        if status == 3 {
            assert!(sol["objective"].is_null() && sol["best_bound"].is_null());
            assert!(sol["primal"].as_array().unwrap().is_empty());
        }
    }
}

#[test]
fn big_m_cannot_use_a_fractional_binary() {
    if !available() {
        return;
    }
    let out = run_model(
        "positive variable x;binary variable b;variable z;
         equations c,o;c..x=l=1e7*b; o..z=e=sqr(x-1)+0.5*b;
         model m/all/;solve m using minlp min z;",
    );
    let sol = &out["solves"][0];
    assert_eq!(sol["model_status"], 1, "{sol}");
    assert_eq!(sol["primal"][2], 1.);
    assert!((sol["objective"].as_f64().unwrap() - 0.5).abs() < 1e-6);
}

#[test]
fn centered_fixed_columns_are_restored_and_checked_in_original_units() {
    if !available() {
        return;
    }
    let source = "integer variable n;n.up=3;positive variable x;variables y,z;
        y.fx=1e16;equations o,e; o..z=e=sqr(n)+sqr(x)+y/1e16+log(y)*x;";
    let solve = |rhs: &str| {
        let v = run_model(&format!(
            "{source} e..y-x=e={rhs}; model m/all/; solve m using minlp min z;"
        ));
        v["solves"][0].clone()
    };
    let sol = solve("1e16-4");
    assert_eq!(sol["model_status"], 1, "{sol}");
    assert_eq!(sol["primal"][3], 1e16);
    assert!((sol["objective"].as_f64().unwrap() - (17. + 4. * 1e16_f64.ln())).abs() < 1e-6);
    let price = sol["duals"][1].as_f64().unwrap();
    assert!((price + 8. + 1e16_f64.ln()).abs() < 1e-5, "{sol}");
    // An unrepresentable RHS changes the folded constraint. A good
    // numerical solve in centered coordinates must not conceal that.
    let shifted = solve("1e16-1");
    assert_eq!(shifted["model_status"], 6, "{shifted}");
    let impossible = solve("1e16+8");
    assert!(
        !matches!(impossible["model_status"].as_i64(), Some(1 | 2 | 8)),
        "{impossible}"
    );
}

#[test]
fn tiny_objectives_and_large_offsets_do_not_hide_the_binary_choice() {
    if !available() {
        return;
    }
    for (capacity, profit, optimum, tolerance) in [
        ("1.4-b", "1e-9*(x+sqr(x)+0.1*b)", 2e-9, 1e-12),
        ("0.4+0.6*b", "1e10+sqr(x)-0.9*b", 1e10 + 0.16, 1e-4),
    ] {
        let out = run_model(&format!(
            "binary variable b;positive variable x;x.up=1;variable z;
             equations c,o;c..x=l={capacity};o..z=e={profit};
             model m/all/;m.optca=0;m.optcr=0;solve m using minlp max z;"
        ));
        let sol = &out["solves"][0];
        assert!(matches!(sol["model_status"].as_i64(), Some(1 | 8)), "{sol}");
        assert!(
            (sol["objective"].as_f64().unwrap() - optimum).abs() < tolerance,
            "{sol}"
        );
        assert_eq!(sol["primal"][2], 0.);
    }
}

#[test]
fn fixed_affine_balances_need_independent_contradictions() {
    if !available() {
        return;
    }
    let solve = |row: &str| {
        let v = run_model(&format!(
            "integer variable n;n.up=3;positive variable x;variables y,z;
             y.fx=1e16;equations o,e; e..{row};o..z=e=x+sqr(n);
             model m/all/;m.holdfixed=0;solve m using miqcp min z;"
        ));
        v["solves"][0].clone()
    };
    for row in ["1e-9*y-1e-9*x=e=1e7+8e-9", "1e-9*x-1e-9*y=l=-1e7-8e-9"] {
        let sol = solve(row);
        assert_eq!(sol["model_status"], 10, "{sol}");
        assert!(sol["primal"].as_array().unwrap().is_empty());
    }
    // A one-unit discrepancy is invisible in only the folded form.
    // The source is infeasible, the folded row admits x = 0.
    let sol = solve("y-x=e=1e16+1");
    assert_eq!(sol["model_status"], 6, "{sol}");
    let finite = solve("y-x=e=1e16-4");
    assert_eq!(finite["model_status"], 1, "{finite}");
}

#[test]
fn bounded_integer_quadratics_agree_with_enumeration() {
    if !available() {
        return;
    }
    for (a, q, d) in [(2, -3, 4), (-3, 1, -2), (1, 5, 7), (-1, -5, 2)] {
        let mut feasible = Vec::new();
        for n in -2..=3 {
            for b in 0..=1 {
                for c in 0..=1 {
                    if n * n + 2 * b - 3 * c <= 4 {
                        feasible
                            .push(a * (n - 1) * (n - 1) + q * b * n + 2 * b - 3 * c + d * b * c);
                    }
                }
            }
        }
        for (sense, best) in [
            ("min", *feasible.iter().min().unwrap()),
            ("max", *feasible.iter().max().unwrap()),
        ] {
            let v = run_model(&format!(
                "integer variable n;n.lo=-2;n.up=3;binary variables b,c;variable z;
                 equations budget,o;budget..sqr(n)+2*b-3*c=l=4;
                 o..z=e=({a})*sqr(n-1)+({q})*b*n+2*b-3*c+({d})*b*c;
                 model m/all/;m.optca=0;m.optcr=0; solve m using miqcp {sense} z;"
            ));
            let sol = &v["solves"][0];
            assert_eq!(sol["model_status"], 1, "{a} {q} {d} {sense} {sol}");
            assert_eq!(sol["objective"], f64::from(best), "{sol}");
        }
    }
}

#[test]
fn infinite_priority_relaxes_just_that_column() {
    if !available() {
        return;
    }
    let v = run_model(
        "integer variable n;n.up=3;binary variable b; b.prior=inf;variable z;
         equation o;o..z=e=sqr(n-1.6)+sqr(b-0.25);
         model m/all/;solve m using minlp min z;",
    );
    let sol = &v["solves"][0];
    assert_eq!(sol["model_status"], 1, "{sol}");
    assert_eq!(sol["primal"][1], 2.);
    assert!((sol["primal"][2].as_f64().unwrap() - 0.25).abs() < 1e-6);
    assert!((sol["objective"].as_f64().unwrap() - 0.16).abs() < 1e-6);
}

#[test]
fn a_strict_gap_leaves_a_worse_basin_unproven() {
    if !available() {
        return;
    }
    // At x=0 the first objective has a local minimum, 62 above the best
    // point. The gap is small only next to the sum of the large terms.
    for (rest, status) in [
        ("200*sqr(x)-300*power(x,3)+100*power(x,4)", 8),
        ("200*sqr(x-1)", 1),
    ] {
        let out = run_model(&format!(
            "binary variable b; variables x,y,w,z; y.lo=0; y.up=1; w.lo=0; w.up=1;
             x.lo=0; x.up=2; equations c,o; c.. y+w=e=1;
             o.. z=e=1e9*y+1e9*w+b+{rest}; model m/all/;
             m.optca=0; m.optcr=0; solve m using minlp min z;"
        ));
        assert_eq!(out["solves"][0]["model_status"], status, "{out}");
    }
}

#[test]
fn rounding_of_expanded_factors_on_free_columns_keeps_the_proof() {
    if !available() {
        return;
    }
    let solve = |more: &str, rows: &str| {
        run_model(&format!(
            "binary variable b; variables x, y, z; variable w; w.lo=0; w.up=1; equations o, e;
             o.. z=e=2.7*(sqr(b-0.3)+sqr(x-1.1)+0.7*sqr(y))+0.9*b{more};
             e.. {rows}; model m/all/; solve m using minlp min z;"
        ))["solves"][0]
            .clone()
    };
    let sol = solve("+w", "x+y=g=7.3+3*b");
    assert_eq!(sol["model_status"], 1, "{sol}");
    // At b=0 the shares of 6.2 are 0.7 and 1 to 1.7.
    let best = 2.7 * (0.09 + 0.7 / 1.7 * 6.2 * 6.2);
    assert!((sol["objective"].as_f64().unwrap() - best).abs() < 1e-6);
    let sol = solve("+w", "sqr(2.7*x-1.1)+0.7*sqr(y)=l=-3*b-0.1");
    assert_eq!(sol["model_status"], 10, "{sol}");
    // The slope of w is lost in the compiled row, and with it its marginal.
    let sol = solve("+w*(1+1e16)-w*1e16", "x+y=g=7.3+3*b");
    assert_eq!(sol["model_status"], 7, "{sol}");
}

#[test]
fn a_large_constant_part_does_not_hide_an_open_gap() {
    if !available() {
        return;
    }
    // At u = sqr(x) the variable part is 0.4 x^2 - 0.6 x^3 + 0.2 x^4. It
    // is 0 at the start and -0.124 at x = 1.64.
    let out = run_model(
        "binary variable b; variables x, u, y, w, z; equations c, q, o;
         y.lo=0; y.up=1; w.lo=0; w.up=1; x.lo=0; x.up=2; u.lo=0; u.up=4;
         c.. y+w=e=1; q.. u=e=sqr(x);
         o.. z=e=1e9*y+1e9*w+b+0.4*u-0.6*u*x+0.2*sqr(u);
         model m/all/; m.optca=0; m.optcr=0; solve m using miqcp min z;",
    );
    let sol = &out["solves"][0];
    let gap = sol["objective"].as_f64().unwrap() - sol["best_bound"].as_f64().unwrap();
    assert!(gap > 0.1 && sol["model_status"] == 8, "{sol}");
}

#[test]
fn a_convex_switch_is_proven_without_an_allowed_gap() {
    // The tolerance of the rows alone is worth more than the gap of 0. The
    // optimum follows by hand from the four choices of the switches.
    if !available() {
        return;
    }
    for (goals, weights, costs, constant, best) in [
        ([3.8, 3.8], [0.6, 2.6], [4.6, 4.4], 0., 9.),
        ([0.8, 3.4], [2.3, 2.2], [2.5, 4.], 0., 5.472),
        ([2.9, 1.], [17., 22.], [50., 33.], 1e6, 1_000_072.),
    ] {
        let ([g, h], [v, w], [c, d]) = (goals, weights, costs);
        let out = run_model(&format!(
            "positive variables x, y; binary variables a, b; variable z; x.up=5; y.up=5;
             equations o, e, f; e.. x=l=5*a; f.. y=l=5*b;
             o.. z=e={constant}+{v}*power(x-{g},2)+{c}*a+{w}*power(y-{h},2)+{d}*b;
             model m/all/; m.optca=0; m.optcr=0; solve m using minlp min z;"
        ));
        let result = &out["solves"][0];
        assert_eq!(result["model_status"], 1, "{result}");
        let gap = result["objective"].as_f64().unwrap() - best;
        assert!(gap.abs() <= 1e-9 * best, "{result}");
    }
}

#[test]
fn an_objective_in_large_units_is_solved_and_never_called_infeasible() {
    if !available() {
        return;
    }
    // x is 0, or 4.4 or 9 units at a fixed cost. Rounding of z alone is
    // more than 1e-6 from about 1e10 on.
    for e in [0, 3, 6, 9] {
        for (goal, sense, sign) in [("z", "min", 1.), ("-z", "max", -1.)] {
            let out = run_model(&format!(
                "positive variable x;binary variable b;variable z;equations o,e;
                 o..{goal}=e=8.8*sqr(x-47e{e})+800e{}*b;e..x=l=4.4e{e}*b;
                 model m/all/;solve m using miqcp {sense} z;",
                2 * e
            ));
            let sol = &out["solves"][0];
            let unit = 10f64.powi(e);
            let z = sign * (8.8 * 42.6 * 42.6 + 800.) * unit * unit;
            assert_eq!(sol["model_status"], 1, "{sol}");
            assert!(
                (sol["objective"].as_f64().unwrap() / z - 1.).abs() < 1e-6,
                "{sol}"
            );
            assert_eq!(sol["primal"][2], 1., "{sol}");
        }
    }
}

#[test]
fn large_terms_that_cancel_earn_no_room_in_the_objective_row() {
    if !available() {
        return;
    }
    // z is at most 0, but its terms are about 1e18. What their rounding
    // leaves of z must not become an optimum.
    let out = run_model(
        "variables x,y,z;binary variable b;equations o,e;x.lo=1e9;x.up=2e9;x.l=1.5e9;
         o..z=e=sqr(x)-sqr(y)+b;e..y=e=x;model m/all/;solve m using miqcp min z;",
    );
    let sol = &out["solves"][0];
    if let (Some(1 | 2 | 8), Some(z)) = (sol["model_status"].as_i64(), sol["objective"].as_f64()) {
        let [x, y, b] = [1, 2, 3].map(|j| sol["primal"][j].as_f64().unwrap());
        assert!((z - ((x - y) * (x + y) + b)).abs() < 1e-5, "{sol}");
    }
}

#[test]
fn a_run_along_an_unbounded_direction_is_no_integer_solution() {
    if !available() {
        return;
    }
    let out = run_model(
        "variables x,y,z;binary variable b;equations o,e;o..z=e=sqr(x)-y-b;e..y=g=x;
         model m/all/;solve m using miqcp min z;",
    );
    let sol = &out["solves"][0];
    assert!(
        matches!(sol["model_status"].as_i64(), Some(3 | 6 | 7)),
        "{sol}"
    );
}

#[test]
fn the_final_check_allows_the_rounding_of_a_large_objective_too() {
    if !available() {
        return;
    }
    // By enumeration x=4, b=3 is the best: 80e9 - 144e9 + 18e9.
    let out = run_model(
        "integer variables x,b;x.up=8;b.up=3;free variable y,z;equations o,d,r;
         o..z=e=5e9*sqr(y/1e8)-12e9*(y/1e8)*b+2e9*b*b;d..y=e=1e8*x;r..x+b=l=7;
         model m/all/;solve m using minlp min z;",
    );
    let sol = &out["solves"][0];
    assert_eq!(sol["model_status"], 1, "{sol}");
    assert_eq!(sol["solve_status"], 1, "{sol}");
    assert!(
        (sol["objective"].as_f64().unwrap() + 46e9).abs() < 0.01,
        "{sol}"
    );
}
