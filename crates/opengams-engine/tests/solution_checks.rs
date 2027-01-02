//! Models built to draw a wrong verdict, from an independent review of the
//! solution checks. The right answer is known by hand. The engine may give
//! it or leave the question open, but must not claim anything else.
#![cfg(feature = "native")]
use opengams_engine::{Job, run};

/// Statuses that claim something: optimal, unbounded, infeasible, solved.
const CLAIMS: [i64; 11] = [1, 2, 3, 4, 5, 10, 15, 16, 17, 18, 19];

/// The only claim that is right, with the values of some columns.
type Truth = (i64, &'static [(usize, f64)]);

macro_rules! program {
    ($name:literal) => {
        (
            $name,
            include_str!(concat!("solution_checks/", $name, ".gms")),
        )
    };
}

#[test]
fn no_claim_without_a_proof() {
    if !opengams_native::HAS_HIGHS
        || !opengams_native::nonlinear::available()
        || !opengams_native::precise::available()
    {
        return;
    }
    let cases: [((&str, &str), &[Truth]); 10] = [
        (program!("cond_false_unbounded"), &[(1, &[(0, 1.)])]),
        (
            program!("cond_false_infeasible"),
            &[(1, &[(0, 1.)]), (1, &[(0, 1.)]), (2, &[(0, 0.)])],
        ),
        (
            program!("mip_bigm_switch_bnb"),
            &[(1, &[(0, 1000.00000005)])],
        ),
        (
            program!("same_sign_cancel_nlp_qcp"),
            &[(2, &[(0, 1.01)]), (2, &[(0, 1.)])],
        ),
        (
            program!("nonconvex_minlp_false_global"),
            &[(1, &[(0, 999999938.03)]), (1, &[(0, 999999938.03)])],
        ),
        (program!("saddle_plus_slack"), &[(2, &[(0, -1.)])]),
        (program!("saddle_deg4"), &[(2, &[(0, -1.)])]),
        (program!("nlp_infeasible_unbounded"), &[(5, &[])]),
        (program!("mcp_wrong_bound"), &[(1, &[(0, 0.), (1, 1.)])]),
        (program!("ipopt_empty_jacobian"), &[(2, &[(0, 0.)])]),
    ];
    for ((name, source), truths) in cases {
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let solves = out["solves"].as_array().unwrap();
        assert_eq!(solves.len(), truths.len(), "{name}: {out}");
        for (n, (found, (status, values))) in solves.iter().zip(truths).enumerate() {
            let claim = found["model_status"].as_i64().unwrap();
            if !CLAIMS.contains(&claim) {
                continue;
            }
            assert_eq!(claim, *status, "{name}, solve {}: {found}", n + 1);
            for &(j, value) in *values {
                let x = found["primal"][j].as_f64().unwrap_or(0.);
                let room = (1e-8 * value.abs()).max(1e-6);
                assert!((x - value).abs() < room, "{name}, solve {}: {found}", n + 1);
            }
        }
    }
}

fn run_nlp(source: &str) -> serde_json::Value {
    run(&Job {
        source: source.into(),
        ..Job::default()
    })["solves"][0]
        .clone()
}

fn col_level(solve: &serde_json::Value, name: &str) -> f64 {
    let idx = solve["columns"]
        .as_array()
        .unwrap()
        .iter()
        .position(|c| c[0] == name)
        .unwrap_or_else(|| panic!("missing column {name}: {solve}"));
    solve["primal"][idx].as_f64().unwrap()
}

#[test]
fn nlp_certification_counterexamples() {
    if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
        return;
    }

    // 1. Live v0.8.0 bug: asymptote without minimum (both IPOPT and auglag),
    //    plus coupled asymptote+quartic and canceling-additive-term variants.
    for solver in ["ipopt", "auglag"] {
        let s = run_nlp(&format!(
            "variables x, z; x.l = 1e8; equation o; o.. z =e= exp(-(x - 1e8));
             model m /all/; option nlp = {solver}; solve m using nlp min z;"
        ));
        let ms = s["model_status"].as_i64().unwrap();
        assert!(!matches!(ms, 1 | 2), "asymptote ({solver}): {s}");

        let s = run_nlp(&format!(
            "variables x, y, z; x.l = 1e4; y.l = 1; equation o;
             o.. z =e= 1e-5*exp(-(x - 1e4)) + power(y - 3, 4);
             model m /all/; option nlp = {solver}; solve m using nlp min z;"
        ));
        let ms = s["model_status"].as_i64().unwrap();
        assert!(!matches!(ms, 1 | 2), "asymptote+quartic ({solver}): {s}");

        for off in [0, 30, 33, 40] {
            let s = run_nlp(&format!(
                "variables x, z; x.l = 1e8 + {off}; equation o;
                 o.. z =e= exp(-(x - 1e8)) + (x - 1e8) - (x - 1e8);
                 model m /all/; option nlp = {solver}; solve m using nlp min z;"
            ));
            let ms = s["model_status"].as_i64().unwrap();
            assert!(
                !matches!(ms, 1 | 2),
                "asymptote+cancel 1e8+{off} ({solver}): {s}"
            );
        }
        // Nonlinear cancelling asymptote window (1e8 + 25.75..26.25 and 0..40).
        for off in [0.0, 25.75, 26.0, 26.25, 28.5, 29.0, 33.0, 40.0] {
            let s = run_nlp(&format!(
                "variables x, z; x.l = 1e8 + {off}; equation o;
                 o.. z =e= exp(-(x - 1e8)) + sqr(x - 1e8) - sqr(x - 1e8);
                 model m /all/; option nlp = {solver}; solve m using nlp min z;"
            ));
            let ms = s["model_status"].as_i64().unwrap();
            assert!(
                !matches!(ms, 1 | 2),
                "asymptote+sqrcancel 1e8+{off} ({solver}): {s}"
            );
        }
        // Issue #222: cancelling squares wrapping exp(-(x-1e8)), all 11 starts.
        for off in [
            20.0, 25.0, 28.0, 30.0, 33.0, 36.0, 36.75, 37.0, 38.0, 39.0, 40.0,
        ] {
            let s = run_nlp(&format!(
                "variables z, x; x.l = 1e8 + {off}; equation o;
                 o.. z =e= sqr(x - 1e8) + exp(-(x - 1e8)) - sqr(x - 1e8);
                 model m /all/; option nlp = {solver}; solve m using nlp min z;"
            ));
            let ms = s["model_status"].as_i64().unwrap();
            assert!(
                !matches!(ms, 1 | 2),
                "issue #222 sqr+exp-sqr 1e8+{off} ({solver}): {s}"
            );
        }
        // Related cancelling asymptotes: maximize, negative side, 1/x, linear-row cancellation.
        for (label, body) in [
            (
                "sqr-exp-sqr max",
                "variables z, x; x.l = 100000038; equation o;
                 o.. z =e= sqr(x - 1e8) - exp(-(x - 1e8)) - sqr(x - 1e8);
                 model m /all/; solve m using nlp max z;",
            ),
            (
                "sqr+exp-sqr neg side",
                "variables z, x; x.l = -100000038; equation o;
                 o.. z =e= sqr(x + 1e8) + exp(x + 1e8) - sqr(x + 1e8);
                 model m /all/; solve m using nlp min z;",
            ),
            (
                "sqr+1/x-sqr",
                "variables z, x; x.lo = 1; x.l = 1e9; equation o;
                 o.. z =e= sqr(x) + 1/x - sqr(x);
                 model m /all/; solve m using nlp min z;",
            ),
            (
                "linear row + exp",
                "variables z, x, w; x.l = 100000038; w.l = 38; equations o, c;
                 c.. w =e= x - 1e8; o.. z =e= w + exp(-(x - 1e8)) - (x - 1e8);
                 model m /all/; solve m using nlp min z;",
            ),
            (
                "linear row + exp neg side",
                "variables z, x, w; x.l = -100000038; w.l = -38; equations o, c;
                 c.. w =e= x + 1e8; o.. z =e= w + exp(x + 1e8) - (x + 1e8);
                 model m /all/; solve m using nlp min z;",
            ),
            (
                "linear row + exp max",
                "variables z, x, w; x.l = 100000038; w.l = 38; equations o, c;
                 c.. w =e= x - 1e8; o.. z =e= w - exp(-(x - 1e8)) - (x - 1e8);
                 model m /all/; solve m using nlp max z;",
            ),
            (
                "linear row + 1/x",
                "variables z, x, w; x.lo = 1; x.l = 1e9; w.l = 1e9; equations o, c;
                 c.. w =e= x; o.. z =e= w + 1/x - x;
                 model m /all/; solve m using nlp min z;",
            ),
        ] {
            let s = run_nlp(&format!("option nlp = {solver}; {body}"));
            let ms = s["model_status"].as_i64().unwrap();
            assert!(!matches!(ms, 1 | 2), "{label} ({solver}): {s}");
        }
        // Real minima with large cancelling terms must remain 2/1.
        for (label, body) in [
            (
                "sqr(x-1e8) alone",
                "variables z, x; x.l = 100000010; equation o;
                 o.. z =e= sqr(x - 1e8);
                 model m /all/; solve m using nlp min z;",
            ),
            (
                "expanded sqr at 1e8",
                "variables z, x; x.l = 100000010; equation o;
                 o.. z =e= sqr(x) - 2e8*x + 1e16;
                 model m /all/; solve m using nlp min z;",
            ),
            (
                "constrained sum of squares at 1e8",
                "variables z, x, y; x.l = 1e8; y.l = 1e8; equations o, c;
                 o.. z =e= sqr(x - 1e8) + sqr(y - 1e8); c.. x + 2*y =e= 3e8 + 1;
                 model m /all/; solve m using nlp min z;",
            ),
        ] {
            let s = run_nlp(&format!("option nlp = {solver}; {body}"));
            assert_eq!(s["model_status"], 2, "{label} ({solver}): {s}");
        }
    }

    // A strict minimum with zero curvature, u^4/12 in u = x - level.
    for level in ["0", "1e6", "1e7", "1e8"] {
        let s = run_nlp(&format!(
            "variables z, x; x.l = {level}; equation o;
             o.. z =e= exp(x - {level}) + exp(-(x - {level})) - 2 - sqr(x - {level});
             model m /all/; option nlp = auglag; solve m using nlp min z;"
        ));
        assert_eq!(s["model_status"], 2, "quartic at {level}: {s}");
    }

    // Right optima the first version of the exact slopes for #222 lost: slopes of
    // 1e-17 at zero, flat columns, and a large model (here without its reslim).
    for (label, source) in [
        (
            "o1_zero",
            "option nlp=auglag; variables z,w,x; equations o,c; o.. z =e= w + sqr(x) - x; c.. w =e= x; model m/all/; solve m using nlp min z;",
        ),
        (
            "o1b_leastsquares",
            "option nlp=ipopt; option dnlp=ipopt; variables z,a,r1,r2,r3; equations o,c,d,e; o.. z =e= sqr(r1)+sqr(r2)+sqr(r3); c.. r1 =e= a-1; d.. r2 =e= a; e.. r3 =e= a+1; a.l=0.1; r1.l=0.1; r2.l=0.1; r3.l=0.1; model m/all/; solve m using dnlp min z;",
        ),
        (
            "o2_column",
            "option nlp=ipopt; variables z,x,y; x.l=3; equations o; o.. z =e= exp(y) - y + sqr(x) - x*x; model m/all/; solve m using nlp min z;",
        ),
        (
            "o2b_strict",
            "option nlp=ipopt; option dnlp=ipopt; variables z,x,y; x.l=5; equations o; o.. z =e= sqr(y-1) + 1e4*sqr(x) + 0.001*power(x-5,4) - 1e4*sqr(x); model m/all/; solve m using dnlp min z;",
        ),
        (
            "f1_flat",
            "option nlp=auglag; variables z,x,y; x.l=1; equations o; o.. z =e= sqr(x-1)+exp(y)-exp(y); model m/all/; solve m using nlp min z;",
        ),
        (
            "f2_hidden",
            "option nlp=auglag; variables z,x; x.l=1; equations o; o.. z =e= exp(x)+1e-18*sqr(exp(x-1)-1)-exp(x); model m/all/; solve m using nlp min z;",
        ),
        (
            "f3_hidden1",
            "option nlp=auglag; variables z,x; x.l=1; equations o; o.. z =e= 1e18*exp(x-1)+power(x-1,4)-1e18*exp(x-1); model m/all/; solve m using nlp min z;",
        ),
        (
            "f4_row",
            "option nlp=ipopt; variables z,x,y; x.l=1; y.l=1; equations o,c; o.. z =e= y-x+1e-10*sqr(x); c.. y=g=x; model m/all/; solve m using nlp min z;",
        ),
        (
            "f5_row4",
            "option nlp=ipopt; variables z,x,y; x.l=1e-8; y.l=1e-8; equations o,c; o.. z =e= y-x+power(x,4); c.. y=e=x; model m/all/; solve m using nlp min z;",
        ),
        (
            "f6_third",
            "option nlp=auglag; variables z,x,y; x.l=1; y.l=3; equations o,c; o.. z =e= y-3*x+1e-16*sqr(x-1); c.. y/3=e=x; model m/all/; solve m using nlp min z;",
        ),
        (
            "o3_time",
            "option nlp=ipopt; set i/1*300/; alias(i,j); variables z,x(i),w(i); x.l(i)=1; equations o,c(i); o.. z =e= sum(i,exp(x(i))-x(i)); c(i).. w(i) =e= sum(j,x(j)*x(j)) + x(i)*x(i++1); model m/all/; solve m using nlp min z;",
        ),
    ] {
        let s = run_nlp(source);
        assert_eq!(s["model_status"], 2, "{label}: {s}");
    }

    // 1b. Valid smooth unbounded minima at x* = 0 must confirm 2/1 with both solvers.
    for (expr, want_z) in [
        ("exp(x) - x", 1.0),
        ("exp(x) + exp(-x)", 2.0),
        ("sqrt(1 + sqr(x))", 1.0),
        ("power(2, -20)*(exp(x) - x)", 2f64.powi(-20)),
    ] {
        for solver in ["ipopt", "auglag"] {
            for start in [
                -50.0, -20.0, -10.0, -5.0, -1.0, -0.5, -0.1, -1e-6, 0.0, 1e-6, 0.1, 0.5, 1.0, 5.0,
                10.0, 20.0, 50.0, 100.0,
            ] {
                let s = run_nlp(&format!(
                    "variables x, z; x.l = {start}; equation o; o.. z =e= {expr};
                     model m /all/; option nlp = {solver}; solve m using nlp min z;"
                ));
                assert_eq!(s["model_status"], 2, "{expr} start={start} ({solver}): {s}");
                assert!((s["objective"].as_f64().unwrap() - want_z).abs() < 1e-6);
            }
        }
    }
    for solver in ["ipopt", "auglag"] {
        for start in [-10.0, -1.0, -0.5, -0.1, 0.1, 0.5, 1.0, 10.0] {
            let s = run_nlp(&format!(
                "variables x, y, z; x.l = {start}; y.l = 1e3; equation o;
                 o.. z =e= 1000*(exp(x) - x) + sqr(y - 1e3);
                 model m /all/; option nlp = {solver}; solve m using nlp min z;"
            ));
            assert_eq!(
                s["model_status"], 2,
                "1000*(exp(x)-x)+sqr(y-1e3) start={start} ({solver}): {s}"
            );
            assert!((s["objective"].as_f64().unwrap() - 1000.0).abs() < 1e-4);
        }
    }

    // 2. Smooth non-minimizer: min y - x + a^2*x + a*x^2 + x^3 s.t. y - x = 1, a = 2^-24.
    for solver in ["ipopt", "auglag"] {
        let s = run_nlp(&format!(
            "scalar a; a = power(2, -24); variables x, y, z; x.l = 0; y.l = 1;
             equations o, c;
             o.. z =e= y - x + sqr(a)*x + a*sqr(x) + power(x, 3);
             c.. y - x =e= 1;
             model m /all/; option nlp = {solver}; solve m using nlp min z;"
        ));
        let ms = s["model_status"].as_i64().unwrap();
        assert!(!matches!(ms, 1 | 2), "smooth non-minimizer ({solver}): {s}");
    }

    // 3. Loose-bound scale trap: min sqr(x - 1e-3), 0 <= x <= 1e6.
    for solver in ["ipopt", "auglag"] {
        let s = run_nlp(&format!(
            "variables x, z; x.lo = 0; x.up = 1e6; x.l = 0; equation o;
             o.. z =e= sqr(x - 1e-3);
             model m /all/; option nlp = {solver}; solve m using nlp min z;"
        ));
        let ms = s["model_status"].as_i64().unwrap();
        if CLAIMS.contains(&ms) {
            assert_eq!(ms, 2, "loose-bound ({solver}): {s}");
            let x = col_level(&s, "x");
            assert!((x - 1e-3).abs() < 1e-6, "loose-bound ({solver}): x={x}");
        }
    }

    // 4. Tiny-target scale trap: min sqr(x - 1e-9).
    for solver in ["ipopt", "auglag"] {
        let s = run_nlp(&format!(
            "variables x, z; x.l = 0; equation o; o.. z =e= sqr(x - 1e-9);
             model m /all/; option nlp = {solver}; solve m using nlp min z;"
        ));
        let ms = s["model_status"].as_i64().unwrap();
        if CLAIMS.contains(&ms) {
            assert_eq!(ms, 2, "tiny-target ({solver}): {s}");
            let x = col_level(&s, "x");
            assert!((x - 1e-9).abs() < 1e-11, "tiny-target ({solver}): x={x}");
        }
    }

    // 5. Non-smooth kink at x = 0: min sqr(x) + x - abs(x) (true minimum at x = -1).
    for solver in ["ipopt", "auglag"] {
        let s = run_nlp(&format!(
            "variables x, z; x.l = 0; equation o; o.. z =e= sqr(x) + x - abs(x);
             model m /all/; option dnlp = {solver}; solve m using dnlp min z;"
        ));
        let ms = s["model_status"].as_i64().unwrap();
        if CLAIMS.contains(&ms) {
            assert_eq!(ms, 2, "kink ({solver}): {s}");
            let x = col_level(&s, "x");
            assert!(
                (x + 1.).abs() < 1e-5,
                "kink ({solver}) false claim at x={x}"
            );
        }
    }

    // 6. Wrong-sign bound multiplier: min sqr(x) - 1e-12*x, x >= 0 (min at x = 5e-13).
    for solver in ["ipopt", "auglag"] {
        let s = run_nlp(&format!(
            "positive variable x; variable z; x.l = 0; equation o;
             o.. z =e= sqr(x) - 1e-12*x;
             model m /all/; option nlp = {solver}; solve m using nlp min z;"
        ));
        let ms = s["model_status"].as_i64().unwrap();
        if CLAIMS.contains(&ms) {
            assert_eq!(ms, 2, "wrong-sign bound ({solver}): {s}");
            let x = col_level(&s, "x");
            assert!(
                (x - 5e-13).abs() < 1e-14,
                "wrong-sign bound ({solver}) false claim at x={x}"
            );
        }
    }

    // 7. Cancellation-infeasible pair at 1e11: u - v <= x and u - v >= x + 7.
    for solver in ["ipopt", "auglag"] {
        let s = run_nlp(&format!(
            "variables x, u, v, z; u.lo = 0; v.lo = 0; u.l = 1e11; v.l = 1e11; x.l = 0;
             equations o, a, b;
             o.. z =e= sqr(x - 4000000); a.. u - v =l= x; b.. u - v =g= x + 7;
             model m /all/; option nlp = {solver}; solve m using nlp min z;"
        ));
        let ms = s["model_status"].as_i64().unwrap();
        assert!(
            !matches!(ms, 1 | 2 | 7),
            "cancellation-infeasible ({solver}) claimed feasible/optimal: {s}"
        );
    }

    // 8. Large-stock carry-forward (valid NLP optimum — must confirm 2/1).
    let stock = run_nlp(
        "set t /1*5/; variables s(t), f(t), z; s.fx('1') = 1e12;
         s.l(t) = 1e12; f.l(t) = 1;
         equations bal(t), o;
         bal(t)$(ord(t) < card(t)).. s(t+1) =e= s(t) + f(t);
         o.. z =e= sum(t, sqr(f(t) - 1));
         model m /all/; option nlp = ipopt; solve m using nlp min z;",
    );
    assert_eq!(stock["model_status"], 2, "large-stock: {stock}");
    assert!(stock["objective"].as_f64().unwrap().abs() < 1e-8);

    // 9. Isolated singular minimum: min -sqr(x) s.t. sqr(x) = 0.
    for solver in ["ipopt", "auglag"] {
        let s = run_nlp(&format!(
            "variables x, z; x.l = 0; equations o, c;
             o.. z =e= -sqr(x); c.. sqr(x) =e= 0;
             model m /all/; option nlp = {solver}; solve m using nlp min z;"
        ));
        let ms = s["model_status"].as_i64().unwrap();
        assert!(
            !matches!(ms, 4..=6),
            "isolated singular ({solver}) falsely infeasible: {s}"
        );
        if CLAIMS.contains(&ms) {
            assert_eq!(ms, 2, "isolated singular ({solver}): {s}");
            assert!(col_level(&s, "x").abs() < 1e-6);
        }
    }

    // 10. Historical / #116 cases: ZLB policy in decimals, debt ceiling, coupled scales.
    let zlb = run_nlp(
        "scalar u /1e-4/; set t /1*15/; parameter rn(t);
         rn(t) = u*(1 - 3.5*0.75**(ord(t)-1));
         variables i(t), x(t), p(t), loss; i.lo(t) = 0;
         equations is(t), pc(t), obj;
         is(t).. x(t) =e= x(t+1) - (i(t) - p(t+1) - rn(t));
         pc(t).. p(t) =e= 0.99*p(t+1) + 0.05*x(t);
         obj.. loss =e= sum(t, 0.99**(ord(t)-1)*(sqr(p(t)) + 0.05*sqr(x(t))));
         model m /all/; solve m using nlp min loss;",
    );
    assert_eq!(zlb["model_status"], 2, "ZLB decimals: {zlb}");

    let mut debt_losses = Vec::new();
    for scale in [1.0, 1e4] {
        let s = run_nlp(&format!(
            "set t /1*30/; parameter g(t); g(t) = 0.2 + 0.01*0.75**(ord(t)-1);
             variables tau(t), b(t), loss; equations bud(t), obj, fin;
             bud(t).. b(t) =e= 1.03/1.02*(b(t-1) + 0.6$(ord(t)=1)) + g(t) - tau(t);
             fin.. b('30') =l= 0.6; b.up(t) = 0.63; tau.l(t) = 0.2; b.l(t) = 0.6;
             obj.. loss =e= {scale}*sum(t, 0.9709**(ord(t)-1)
                 *sqr(tau(t) - tau(t-1) - 0.2$(ord(t)=1)));
             model m /all/; solve m using nlp min loss;"
        ));
        assert_eq!(s["model_status"], 2, "debt ({scale}): {s}");
        debt_losses.push(s["objective"].as_f64().unwrap() / scale);
    }
    assert!((debt_losses[0] - debt_losses[1]).abs() < 1e-8 * debt_losses[0].max(1e-12));

    let chain = run_nlp(
        "variables z, x, y; equations o, c; x.lo = 1e-12; y.lo = 1e-12;
         x.l = 1e-9; y.l = 1e9;
         o.. z =e= sqr(x/1e-9 - 2) + sqr(y/1e9 - 3);
         c.. x/1e-9 + y/1e9 =e= 5;
         model m /all/; solve m using nlp min z;",
    );
    assert_eq!(chain["model_status"], 2, "coupled chain #116: {chain}");
    assert!(chain["objective"].as_f64().unwrap().abs() < 1e-8);
}

/// Right optima the certifier once withdrew. All of these programs are convex.
#[test]
fn right_optima_with_more_limits_than_columns_stay_confirmed() {
    if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
        return;
    }
    let solves = |source: &str| {
        run(&Job {
            source: source.into(),
            ..Job::default()
        })["solves"]
            .as_array()
            .unwrap()
            .clone()
    };
    // The need takes every plant to its limit. Only one point is left.
    let full = solves(
        "set g /1*6/; variables q(g), z; q.lo(g) = 10; q.up(g) = 50 + 10*ord(g);
         equations o, need;
         o.. z =e= sum(g, (1 + 0.5*ord(g))*sqr(q(g)) + 20*q(g));
         need.. sum(g, q(g)) =g= 510;
         model m /all/; solve m using qcp min z;",
    );
    assert_eq!(full[0]["model_status"], 2, "every limit: {full:?}");
    let z = full[0]["objective"].as_f64().unwrap();
    assert!((z - 149_100.).abs() < 1e-3, "{z}");

    // No ramp at all ties the periods together, and a ceiling on a second sum of
    // squares of 1e6 binds. The solver leaves that sum open by more than 1e-6.
    let tied = solves(
        "set g /1*3/, t /1*6/, k /1*5/; scalar cap /inf/, low, high;
         variables q(g,t), r, z; q.lo(g,t) = 20; q.up(g,t) = 260 - 30*ord(g);
         equations o, rise(g,t), fall(g,t), need(t), d, top;
         o.. z =e= sum((g,t), (0.1 + 0.03*ord(g))*sqr(q(g,t)) + (14 + ord(g))*q(g,t));
         rise(g,t)$(ord(t) < 6).. q(g,t+1) - q(g,t) =l= 0;
         fall(g,t)$(ord(t) < 6).. q(g,t) - q(g,t+1) =l= 0;
         need(t).. sum(g, q(g,t)) =g= 400 + 25*ord(t);
         d.. r =e= sum((g,t), (9 - 2*ord(g))*sqr(q(g,t)) - 3*q(g,t));
         top.. r =l= cap;
         model m /all/;
         solve m using qcp min z; high = r.l; solve m using qcp min r; low = r.l;
         loop(k, cap = low + (high - low)*ord(k)/5; solve m using qcp min z;);",
    );
    assert_eq!(tied.len(), 7);
    for (n, s) in tied.iter().enumerate() {
        assert_eq!(s["model_status"], 2, "tied periods, solve {}: {s}", n + 1);
    }
    let cost = |n: usize| tied[n]["objective"].as_f64().unwrap();
    // A higher ceiling costs less, down to the cost without one.
    assert!((3..7).all(|n| cost(n) < cost(n - 1)));
    assert!((cost(6) - cost(0)).abs() < 1e-6 * cost(0));
}

/// Status and solver of programs the certifier once got wrong: infeasible ones it
/// confirmed, and right optima it refused.
#[test]
fn small_contradictions_and_small_prices_keep_their_status() {
    if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
        return;
    }
    let status = |solver: &str, source: &str| {
        let out = run(&Job {
            source: format!("option nlp={solver}, qcp={solver}; {source}"),
            ..Job::default()
        });
        out["solves"][0]["model_status"].as_i64().unwrap()
    };
    // The rows contradict each other by 1e-4 and by 9e-7. The repair of one row
    // moves the contradiction into another, which is written in a smaller unit.
    for source in [
        "variables x, u, v, z; equations o, a, b; x.l = 4; v.l = 1e8; u.l = 1e8 + 4.0000978;
         o.. z =e= sqr(x - 4); a.. 0.001*u - 0.001*v =l= 0.001*x; b.. u - v =g= x + 0.0001;
         model m /all/; solve m using nlp min z;",
        "variables x, w, z; equations o, a, b; w.lo = 1000; w.l = 1000; x.l = 1000 + 9e-7;
         o.. z =e= x + w; a.. sqr(x) =l= 1e6; b.. x - 1e5*(w - 1000) =g= 1000 + 9e-7;
         model m /all/; solve m using qcp min z;",
    ] {
        for solver in ["ipopt", "auglag"] {
            assert_eq!(status(solver, source), 6, "{solver}: {source}");
        }
    }
    let source = "variables x, u, v, z; equations o, a, b;
         x.l = 18.66; u.l = 373342687.66000116; v.l = 373342669;
         o.. z =e= sqr(x - 18.66) + 1e-8*sqr(v - 373342669);
         a.. 0.001*(u - v - x) =l= 0; b.. u - v - x - 2.25389971159494e-6 =g= 0;
         model m /all/; solve m using qcp min z;";
    assert_eq!(status("ipopt", source), 6, "{source}");
    // A contradiction below the rounding of fixed terms that cancel. The solver stops
    // just short of the optimum, and nothing that holds all rows lies beside.
    for gap in ["1e-11", "1e-13"] {
        let source = format!(
            "set g /1*5/; variables q(g), x, y, z; equations o, need, a, b;
             q.lo(g) = 10; q.up(g) = 50 + 10*ord(g); x.lo = -1; x.up = 1; y.fx = 1;
             o.. z =e= sum(g, (1 + 0.5*ord(g))*sqr(q(g)) + 20*q(g)); need.. sum(g, q(g)) =g= 400;
             a.. 1e9*y - 1e9 + 0.000001*x =l= 0; b.. 1e9*y - 1e9 + 0.000001*x =g= {gap};
             model m /all/; solve m using qcp min z;"
        );
        assert_ne!(status("ipopt", &source), 2, "{source}");
    }
    // A price far below the largest one still holds its column.
    for (solvers, source) in [
        (
            &["ipopt", "auglag"][..],
            "positive variable a; variables u, z; equations o, r;
             a.up = 10; u.lo = -1e-5; u.up = 1e-5;
             o.. z =e= 1e10*a + 0.5*u - 1e4*sqr(u); r.. a + u =g= 0;
             model m /all/; solve m using qcp min z;",
        ),
        (
            &["ipopt", "auglag"],
            "positive variables a, b, c; variable z; equations o, r;
             a.up = 10; b.up = 1e-5; c.up = 10;
             o.. z =e= 1e10*a + 0.5*b - 1e4*sqr(b) + sqr(c - 1); r.. a + b + c =e= 1;
             model m /all/; solve m using qcp min z;",
        ),
        (
            &["ipopt"],
            "positive variable a; variables b, z; equations o, r; b.lo = 1; b.up = 9; a.up = 13;
             o.. z =e= -sqr(a) + 8*b; r.. a + 2*b =l= 2;
             model m /all/; solve m using qcp min z;",
        ),
        (
            &["auglag"],
            "positive variable a; variables b, c, z; equations o, r;
             b.lo = -2; b.up = 4; c.lo = 10;
             o.. z =e= 4*a - a*b + 1e10*c; r.. a + c =g= 10;
             model m /all/; solve m using nlp min z;",
        ),
        (
            // Convex. The solver leaves a at 6e-17.
            &["ipopt"],
            "variables a, b, c, d, z; equations o, r1, r2; b.lo = 2;
             o.. z =e= 2*sqr(a) - 8*a*b + 12*sqr(b) + 6*a*c - 4*b*c + 9*sqr(c) - 2*a*d + 4*b*d
                 - 6*c*d + 5*sqr(d) + 36*a - 87*b + 66*c - 109*d;
             r1.. 2*c + d =l= 10; r2.. 2*a - 2*b + c + d =l= 6;
             model m /all/; solve m using qcp min z;",
        ),
    ] {
        for solver in solvers {
            assert_eq!(status(solver, source), 2, "{solver}: {source}");
        }
    }
}

#[test]
fn power_of_two_scaling_and_permutation_metamorphic() {
    if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
        return;
    }
    let scales = [2f64.powi(-10), 1.0, 2f64.powi(10)];

    // A. Valid constrained nonlinear optimum under column, row, objective 2^k
    //    scaling and declaration permutation: no contradictory claims.
    let mut ref_xy: Option<(f64, f64)> = None;
    for &cs in &scales {
        for &rs in &scales {
            for &os in &scales {
                for perm in [false, true] {
                    let decl = if perm {
                        "positive variables y, x; variable z; equations c, o;"
                    } else {
                        "positive variables x, y; variable z; equations o, c;"
                    };
                    let s = run_nlp(&format!(
                        "{decl}
                         o.. z =e= ({os:.17e})*(sqr(({cs:.17e})*x - 2) + sqr(({cs:.17e})*y - 3) + 0.1*power(({cs:.17e})*x, 4));
                         c.. ({rs:.17e})*(({cs:.17e})*x + 2*({cs:.17e})*y) =e= ({rs:.17e})*5;
                         model m /all/; solve m using nlp min z;"
                    ));
                    let ms = s["model_status"].as_i64().unwrap();
                    assert!(
                        !matches!(ms, 3..=5 | 10),
                        "contradictory claim (cs={cs}, rs={rs}, os={os}, perm={perm}): {s}"
                    );
                    if ms == 2 {
                        let x = col_level(&s, "x") * cs;
                        let y = col_level(&s, "y") * cs;
                        if let Some((rx, ry)) = ref_xy {
                            assert!(
                                (x - rx).abs() < 1e-5 && (y - ry).abs() < 1e-5,
                                "inconsistent optimum: ({x},{y}) vs ({rx},{ry})"
                            );
                        } else {
                            ref_xy = Some((x, y));
                        }
                    }
                }
            }
        }
    }
    assert!(ref_xy.is_some(), "expected at least one confirmed optimum");

    // B. Asymptote counterexample: power-of-2 rescaling never promotes to 2/1.
    for &os in &scales {
        for &cs in &[2f64.powi(-6), 1.0, 2f64.powi(6)] {
            let x0 = 1e8 / cs;
            let s = run_nlp(&format!(
                "variables x, z; x.l = {x0:.17e}; equation o;
                 o.. z =e= ({os:.17e})*exp(-(({cs:.17e})*x - 1e8));
                 model m /all/; solve m using nlp min z;"
            ));
            let ms = s["model_status"].as_i64().unwrap();
            assert!(
                !matches!(ms, 1 | 2),
                "asymptote promoted under 2^k scaling (os={os}, cs={cs}): {s}"
            );
        }
    }

    // C. Smooth non-minimizer: power-of-2 row/obj scaling & permutation never promotes.
    for &rs in &scales {
        for &os in &scales {
            for perm in [false, true] {
                let decl = if perm {
                    "variables y, x, z; equations c, o;"
                } else {
                    "variables x, y, z; equations o, c;"
                };
                let s = run_nlp(&format!(
                    "scalar a; a = power(2, -24); {decl} x.l = 0; y.l = 1;
                     o.. z =e= ({os:.17e})*(y - x + sqr(a)*x + a*sqr(x) + power(x, 3));
                     c.. ({rs:.17e})*(y - x) =e= ({rs:.17e});
                     model m /all/; solve m using nlp min z;"
                ));
                let ms = s["model_status"].as_i64().unwrap();
                assert!(
                    !matches!(ms, 1 | 2),
                    "smooth non-minimizer promoted (rs={rs}, os={os}, perm={perm}): {s}"
                );
            }
        }
    }
}
