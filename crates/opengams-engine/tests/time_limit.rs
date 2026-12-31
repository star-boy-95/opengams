//! Solves with a short time limit, in a process of their own. IPOPT serves
//! one solve at a time, and in the other tests a solve can wait longer for
//! its turn than its own limit.
#![cfg(feature = "native")]
use opengams_engine::{Job, run};

#[test]
fn a_search_that_no_verdict_needs_leaves_time_for_the_others() {
    if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
        return;
    }
    let source = "set i/1*300/; variables x(i),y(i),z; equations o,l(i); x.lo(i)=-9; x.up(i)=9;
         x.l(i)=0.02*sin(7*ord(i)); y.l(i)=x.l(i)/2; l(i).. x(i)=e=2*y(i);
         o.. z=e=sum(i,power(x(i),4)+sqr(x(i)*x(i++1))); model m/all/;
         option nlp=ipopt, reslim=3; solve m using nlp min z;";
    let out = run(&Job {
        source: source.into(),
        ..Default::default()
    });
    let solve = &out["solves"][0];
    let value = solve["objective"].as_f64().unwrap();
    assert!(solve["model_status"] == 2 && value.abs() < 1e-9, "{out}");
}
