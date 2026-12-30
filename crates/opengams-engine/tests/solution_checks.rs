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
    let none: Truth = (0, &[]);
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
        (program!("saddle_deg4"), &[none]),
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
