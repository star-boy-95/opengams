//! Another solution of a complementarity problem, one in which every
//! equation written `=e=` holds.
//!
//! With a small lower bound on every price a model of equations has more
//! solutions than the economy: a price can stand at its bound while its
//! equation misses by any amount. Such an answer is right, and a floor can
//! be meant. So the search only looks once more, from the start, and the
//! first solution stays unless the second one exists and passes all checks.
//! A loop over years only takes the short way again if just those rows are
//! open for which the last year found none.
use super::{complementarity, level, newton};
use crate::ast::Solve;
use crate::generate::{Problem, Row};
use crate::mcp;
use crate::results::Solution;

/// Iterations of IPOPT. Where the bound is meant there is no solution to
/// find, and the search should not take long to say so.
const ITERATIONS: f64 = 300.;

type Point = (Vec<f64>, i32);

/// The `=e=` rows that do not hold although their column could have moved.
fn open(p: &Problem, reduced: &[f64]) -> impl Iterator<Item = usize> {
    let rows = p.rows.iter().enumerate();
    rows.filter(|(_, r)| {
        let free = |j: usize| p.cols[j].lo != p.cols[j].up;
        r.sense == "e" && r.pair.is_some_and(free) && r.redefined(reduced)
    })
    .map(|(i, _)| i)
}

/// The solution of the usual search with these rows as plain equations.
fn usual(p: &Problem, s: &Solve, start: &[f64]) -> Option<Point> {
    if !opengams_native::nonlinear::available() {
        return None;
    }
    let mut q = p.clone();
    let limit = q.options.entry("iterlim".into()).or_insert(ITERATIONS);
    *limit = limit.min(ITERATIONS);
    let equations = |r: &&mut Row| {
        let free = |j: usize| p.cols[j].lo != p.cols[j].up;
        r.sense == "e" && r.pair.is_some_and(free)
    };
    for r in q.rows.iter_mut().filter(equations) {
        r.pair = None;
    }
    let now = crate::clock::Instant::now();
    let (point, _, steps, _) = complementarity::candidate(&q, s, start, now, 0, true).ok()?;
    Some((point, steps))
}

/// The first solution, or one without a redefined equation. `rest` is the
/// model with what is left of its limits.
pub(crate) fn settled(
    p: &Problem,
    s: &Solve,
    first: Solution,
    rest: &dyn Fn(&Problem) -> Option<Problem>,
) -> Solution {
    if s.kind != "mcp"
        || (first.model_status, first.solve_status) != (1, 1)
        || open(p, &first.reduced).next().is_none()
        || !opengams_native::precise::available()
    {
        return first;
    }
    let begin = p.cols.iter().map(|v| v.initial.max(v.lo).min(v.up));
    let start: Vec<_> = begin.collect();
    let answer = |(x, steps): Point| {
        let steps = first.iterations.saturating_add(steps);
        let passes = mcp::certificate::solved(p, &x)
            && !complementarity::rough(p, &x)
            && !level::low(p, s, &start, &x);
        let found = passes.then(|| mcp::finish(p, s, x, 1, steps).ok())??;
        (found.model_status == 1 && open(p, &found.reduced).next().is_none()).then(|| Solution {
            solver: first.solver.clone(),
            message: format!(
                "{}, after a first solution with an equation that is not satisfied",
                newton::message(steps)
            ),
            ..found
        })
    };
    // A point that is no solution yet can be close to one.
    let near = |q: &Problem, (x, steps): Point| {
        answer((x.clone(), steps)).or_else(|| {
            let (x, more) = complementarity::root(q, x, s.line)?;
            answer((x, steps + more))
        })
    };
    let pinned = level::pinned(p, &start);
    let models = || pinned.iter().chain([p]);
    let direct = || {
        models().find_map(|q| {
            let q = rest(q)?;
            answer(complementarity::root(&q, start.clone(), s.line)?)
        })
    };
    let logs = || {
        let q = rest(pinned.as_ref().unwrap_or(p))?;
        near(&q, level::logarithmic(&q, s, &start)?)
    };
    let last = || {
        let q = rest(p)?;
        near(&q, usual(&q, s, &start)?)
    };
    // The long searches have failed for these rows in the last solve.
    let known = open(p, &first.reduced).all(|i| p.known.contains(&i));
    let far = || (!known).then(|| logs().or_else(last))?;
    let found = direct().or_else(far);
    found.unwrap_or(first)
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, Output, run};
    use serde_json::Value;

    fn solve(source: &str) -> Option<Value> {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return None;
        }
        let out = run(&Job {
            source: source.into(),
            options: Options {
                output: Output::Detailed,
                ..Options::default()
            },
        });
        Some(out["solves"][0].clone())
    }

    fn value(s: &Value, name: &str) -> f64 {
        let columns = s["columns"].as_array().unwrap();
        let j = columns.iter().position(|c| c[0] == name).unwrap();
        s["primal"][j].as_f64().unwrap()
    }

    #[test]
    fn an_economy_goes_before_a_price_at_its_small_bound() {
        let source = "
            variables p0,p1,p2,x0,x1,x2,e1,e2,e3,oo;
            equations q_x0,q_x1,q_x2,q_p0,q_p1,q_p2,q_e1,q_e2,q_e3;
            q_x0.. x0 =e= 0.24139102964993214;
            q_x1.. p1 =e= 1.200747855943922*p0**0.3541806994722049*p1**0.3234749281756878*p2**0.3223443723521074;
            q_x2.. p2 =e= 0.26115500430255506*p0**0.40144480244254777*p1**0.3025613897750216*p2**0.29599380778243056;
            q_p0.. p0*x0 =e= 0.26884540662189793*p0*x0+0.3541806994722049*p1*x1+0.40144480244254777*p2*x2;
            q_p1.. p1*x1 =e= 0.35126693570830053*p0*x0+0.3234749281756878*p1*x1+0.3025613897750216*p2*x2;
            q_p2.. p2*x2 =e= 0.37988765766980165*p0*x0+0.3223443723521074*p1*x1+0.29599380778243056*p2*x2;
            q_e1.. e1*1.0176338141395607 =e= e2*2.4367261435508145;
            q_e2.. e1*e2 =e= e3*(e1+e2);
            q_e3.. e3*3.454359957690375 =e= 1.0176338141395607*e1;
            p0.lo=1e-6;
            p1.lo=1e-6;
            p2.lo=1e-6;
            x0.lo=1e-6;
            x1.lo=1e-6;
            x2.lo=1e-6;
            e1.lo=1e-6;
            e2.lo=1e-6;
            e3.lo=1e-6;p0.l=2.3359286210831294;
            p1.l=0.09346972471084196;
            p2.l=0.17518344009611792;
            x0.l=0.1648274610696448;
            x1.l=0.008114160285307427;
            x2.l=0.08217709840787038;
            e1.l=0.9071158398334581;
            e2.l=0.038471658295688216;
            e3.l=0.01866590416304612;
            model m/q_x0.x0,q_x1.x1,q_x2.x2,q_p0.p0,q_p1.p1,q_p2.p2,q_e1.e1,q_e2.e2,q_e3.e3/;
            option reslim=8;
            solve m using mcp;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 1);
        assert!(s.get("redefined").is_none(), "{s}");
        assert!((value(&s, "x0") - 0.24139102964993214).abs() < 1e-6);
    }

    #[test]
    fn an_unused_tax_is_no_level_of_the_second_search() {
        let source = "
            variables w,r,y,p0,p1,x0,x1,l0,l1,k0,k1,t;
            equations qx0,ql0,qk0,qp0,qx1,ql1,qk1,qp1,qr,qy,qw,qt;
            qx0.. x0 =e= l0**0.38*k0**0.62;
            ql0.. w*l0 =e= 0.38*p0*x0;
            qk0.. r*k0 =e= 0.62*p0*x0;
            qp0.. p0*x0 =e= 0.33*y;
            qx1.. x1 =e= l1**0.49*k1**0.51;
            ql1.. w*l1 =e= 0.49*p1*x1;
            qk1.. r*k1 =e= 0.51*p1*x1;
            qp1.. p1*x1 =e= 0.67*y;
            qr.. k0+k1 =e= 40;
            qy.. y =e= w*10+r*40;
            qw.. p0+p1 =e= 2;
            qt.. t =e= 0*y;
            w.l=0.1949; r.l=0.05872; y.l=4.874; p0.l=0.4527; p1.l=0.0672; x0.l=1.059;
            x1.l=1.795; l0.l=0.2093; l1.l=0.6171; k0.l=1.218; k1.l=1.776; t.l=1; w.lo=0;
            r.lo=0; y.lo=0; p0.lo=0; p1.lo=0; x0.lo=0; x1.lo=0; l0.lo=0; l1.lo=0; k0.lo=0;
            k1.lo=0;
            model m/qx0.x0,ql0.l0,qk0.k0,qp0.p0,qx1.x1,ql1.l1,qk1.k1,qp1.p1,qr.r,qy.y,qw.w,qt.t/;
            option reslim=10;
            solve m using mcp;";
        let Some(s) = solve(source) else { return };
        assert_eq!(s["model_status"], 1);
        assert!(s.get("redefined").is_none(), "{s}");
    }

    #[test]
    fn a_floor_that_is_meant_keeps_its_solution() {
        let source = "
            positive variables W, L, Y;
            W.lo=1.5;
            W.l=1.5;
            L.l=1;
            Y.l=1;
            Y.lo=1e-6;
            equations labour, demand, out;
            labour.. 1.5 =e= L;
            demand.. L*W =e= 0.7*Y;
            out.. Y =e= 2*L**0.7;
            model Floor /labour.W, demand.L, out.Y/;
            solve Floor using mcp;
            scalar n;
            n=Floor.numredef;
            display n;";
        let Some(s) = solve(source) else { return };
        assert_eq!((&s["model_status"], value(&s, "w")), (&1.into(), 1.5));
        assert_eq!(s["redefined"], serde_json::json!([0]));
        let message = s["report"]["message"].as_str().unwrap();
        assert!(message.contains("(REDEF): labour with w"), "{message}");
    }

    #[test]
    fn a_loop_over_years_looks_only_once() {
        // The second solve starts from the result of the first.
        let source = "variables w,l,y; equations foc,pr,mk; foc.. w*l =e= 0.5*y;
            pr.. y =e= 0.6324555320336758*l**0.5; mk.. 0.06 =e= l;
            w.lo=2; w.l=2.5; l.l=0.02; y.l=0.08; scalar n1,i1,n2,i2,n3;
            model m/foc.l,pr.y,mk.w/;
            solve m using mcp; n1=m.numredef; i1=m.iterusd;
            solve m using mcp; n2=m.numredef; i2=m.iterusd;
            mk.m=0; w.m=0; l.l=0.02; w.l=2.5;
            solve m using mcp; n3=m.numredef;
            abort$(n1<>1 or n2<>1 or n3<>1) 'a floor that is meant';
            abort$(i2>=i1) 'the second search again', i1, i2;";
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        assert!(out["error"].is_null(), "{}", out["error"]);
    }

    #[test]
    fn a_floor_of_the_last_year_does_not_hide_another_open_row() {
        // The floor of w binds only in the first year. The start of the
        // economy next to it leads to a price at its bound.
        let economy = "variables p0,p1,p2,x0,x1,x2,e1,e2,e3,oo; equations q_x0,q_x1,q_x2,q_p0,q_p1,q_p2,q_e1,q_e2,q_e3; q_x0.. x0 =e= 0.24139102964993214; q_x1.. p1 =e= 1.200747855943922*p0**0.3541806994722049*p1**0.3234749281756878*p2**0.3223443723521074; q_x2.. p2 =e= 0.26115500430255506*p0**0.40144480244254777*p1**0.3025613897750216*p2**0.29599380778243056; q_p0.. p0*x0 =e= 0.26884540662189793*p0*x0+0.3541806994722049*p1*x1+0.40144480244254777*p2*x2; q_p1.. p1*x1 =e= 0.35126693570830053*p0*x0+0.3234749281756878*p1*x1+0.3025613897750216*p2*x2; q_p2.. p2*x2 =e= 0.37988765766980165*p0*x0+0.3223443723521074*p1*x1+0.29599380778243056*p2*x2; q_e1.. e1*1.0176338141395607 =e= e2*2.4367261435508145; q_e2.. e1*e2 =e= e3*(e1+e2); q_e3.. e3*3.454359957690375 =e= 1.0176338141395607*e1; p0.lo=1e-6; p1.lo=1e-6; p2.lo=1e-6; x0.lo=1e-6; x1.lo=1e-6; x2.lo=1e-6; e1.lo=1e-6; e2.lo=1e-6; e3.lo=1e-6;";
        let start = "p0.l=2.3359286210831294; p1.l=0.09346972471084196; p2.l=0.17518344009611792; x0.l=0.1648274610696448; x1.l=0.008114160285307427; x2.l=0.08217709840787038; e1.l=0.9071158398334581; e2.l=0.038471658295688216; e3.l=0.01866590416304612;";
        let floor = "scalar sup/0.06/; variables w,l,y; equations foc,pr,mk; foc.. w*l =e= 0.5*y;
            pr.. y =e= 0.6324555320336758*l**0.5; mk.. sup =e= l; w.lo=2; w.l=2.5; l.l=0.02; y.l=0.08;";
        let source = format!(
            "{economy} {floor} {start} model m/q_x0.x0,q_x1.x1,q_x2.x2,q_p0.p0,q_p1.p1,q_p2.p2,q_e1.e1,q_e2.e2,q_e3.e3,
             foc.l,pr.y,mk.w/; solve m using mcp; abort$(m.numredef=0) 'no floor'; sup=0.02; {start}
             solve m using mcp; abort$(m.modelstat<>1 or m.numredef>0) 'an open row', m.modelstat, m.numredef;"
        );
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source,
            ..Job::default()
        });
        assert!(out["error"].is_null(), "{}", out["error"]);
    }

    #[test]
    fn a_quota_that_is_meant_keeps_its_solution() {
        let source = "
            positive variables M, P;
            M.up=5;
            M.l=4;
            P.l=1;
            P.lo=0.01;
            equations arb, mkt;
            arb.. 1 =e= P;
            mkt.. 10/P =e= M;
            model Quota /arb.M, mkt.P/;
            solve Quota using mcp;";
        let Some(s) = solve(source) else { return };
        assert_eq!((&s["model_status"], value(&s, "m")), (&1.into(), 5.));
        assert_eq!(s["redefined"], serde_json::json!([0]));
    }
}
