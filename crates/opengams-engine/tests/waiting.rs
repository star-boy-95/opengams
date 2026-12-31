//! IPOPT serves one solve at a time. What a solve waits for its turn does
//! not count for its time limit.
#![cfg(feature = "native")]
use opengams_engine::{Job, run};

#[test]
fn solves_at_once_wait_longer_than_their_time_limit() {
    if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
        return;
    }
    // One takes less than a tenth of its limit, all together exceed it.
    let source = "set i/1*300/,j/1*40/; variables x(i),y(i),z; equations o,l(i); x.lo(i)=-9; x.up(i)=9;
         l(i).. x(i)=e=2*y(i); o.. z=e=sum(i,power(x(i),4)+sqr(x(i)*x(i++1))); model m/all/;
         option nlp=ipopt, reslim=1, threadsasync=40; m.solvelink=3; parameter h(j); scalar longest/0/;
         loop(j, x.l(i)=0.02*sin((6+ord(j))*ord(i)); y.l(i)=x.l(i)/2; solve m using nlp min z; h(j)=m.handle);
         while(card(h), loop(j$handlecollect(h(j)), longest=max(longest,m.resusd);
             display$handledelete(h(j)) 'kept'; h(j)=0));
         abort$(longest>1) 'a time above the limit', longest;";
    let out = run(&Job {
        source: source.into(),
        ..Default::default()
    });
    assert!(out["error"].is_null(), "{}", out["error"]);
    let solves = out["solves"].as_array().unwrap();
    assert_eq!(solves.len(), 40);
    for solve in solves {
        assert!(
            solve["model_status"] == 2 && solve["solve_status"] == 1,
            "{} {}",
            solve["model_status"],
            solve["solve_status"]
        );
    }
}
