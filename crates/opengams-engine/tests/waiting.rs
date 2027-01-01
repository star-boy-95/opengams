//! IPOPT serves one solve at a time. What a solve waits for its turn does
//! not count for its time limit. Alone in this process, so that nobody else
//! has the turn.
#![cfg(feature = "native")]
use opengams_engine::{Job, run};
use opengams_native::nonlinear::{self, Evaluate, Options, Problem};
use std::sync::mpsc;
use std::time::Duration;

const LIMIT: u64 = 3;
const HELD: u64 = 6;

/// The equation x = 1. Its first evaluation takes `HELD` seconds, and IPOPT
/// serves nobody else meanwhile.
struct Slow(Option<mpsc::Sender<()>>);

impl Evaluate for Slow {
    fn constraints(&mut self, x: &[f64], values: &mut [f64]) -> bool {
        if let Some(begun) = self.0.take() {
            begun.send(()).unwrap();
            std::thread::sleep(Duration::from_secs(HELD));
        }
        values[0] = x[0];
        true
    }
    fn jacobian(&mut self, _: &[f64], values: &mut [f64]) -> bool {
        values[0] = 1.;
        true
    }
    fn hessian(&mut self, _: &[f64], _: &[f64], _: &mut [f64]) -> bool {
        true
    }
}

#[test]
fn solves_can_wait_longer_than_their_time_limit() {
    if !opengams_native::precise::available() || !nonlinear::available() {
        return;
    }
    let (send, begun) = mpsc::channel();
    let other = std::thread::spawn(move || {
        let p = Problem {
            lower: vec![0.],
            upper: vec![10.],
            row_lower: vec![1.],
            row_upper: vec![1.],
            jacobian: vec![[0, 0]],
            ..Default::default()
        };
        let mut slow = Slow(Some(send));
        let found = p.solve(&[2.], &mut slow, Options::default());
        found.map(|c| c.status)
    });
    begun.recv().unwrap();
    // Three solves in the background and one of the program itself wait at
    // once. Each takes some milliseconds.
    let out = run(&Job {
        source: format!(
            "set j/1*3/; variables x,z; equation o; o.. z =e= sqr(x-1)+exp(x); model m/o/; x.l=2;
             option nlp=ipopt, reslim={LIMIT}, threadsasync=3; parameter h(j),r(*,*);
             m.solvelink=3; loop(j, solve m using nlp min z; h(j)=m.handle);
             m.solvelink=5; solve m using nlp min z;
             r('own','model')=m.modelstat; r('own','solve')=m.solvestat; r('own','time')=m.resusd;
             while(card(h), abort$(readycollect(h,60)) 'no end'; loop(j$handlecollect(h(j)),
                 r(j,'model')=m.modelstat; r(j,'solve')=m.solvestat; r(j,'time')=m.resusd; h(j)=0));
             alias(*,k); abort$(sum(k, r(k,'model'))<>8 or sum(k, r(k,'solve'))<>4) 'no answer', r;
             abort$(smax(k, r(k,'time'))>={HELD}) 'the waiting counts', r;"
        ),
        ..Default::default()
    });
    assert_eq!(other.join().unwrap(), Ok(0));
    assert!(out["error"].is_null(), "{}", out["error"]);
}
