//! Mixed complementarity problems. Solver candidates and the exact
//! complementarity certificate use separate representations of each row.
pub(crate) mod certificate;
pub(crate) mod gradient;
mod newton;
pub(crate) mod sparse;
use crate::ast::Solve;
use crate::error::{Diagnostic, Result, decided};
use crate::generate::Problem;
use crate::nonlinear::complementarity;
use crate::proof::quadratic;
use crate::results::Solution;

/// Rows that the built-in search accepts.
const SEARCH: usize = 2000;

#[derive(Debug)]
pub(crate) enum Stop {
    Iterations = 2,
    Time = 3,
    Precision = 4,
}

pub(crate) struct Budget {
    started: std::time::Instant,
    seconds: f64,
    limit: i32,
    pub(crate) iterations: i32,
}
impl Budget {
    pub(crate) fn new(seconds: f64, limit: i32) -> Self {
        Self {
            started: std::time::Instant::now(),
            seconds,
            limit,
            iterations: 0,
        }
    }
    pub(crate) fn left(&self) -> f64 {
        (self.seconds - self.started.elapsed().as_secs_f64()).max(0.)
    }
    pub(crate) fn time(&self) -> std::result::Result<(), Stop> {
        if self.started.elapsed().as_secs_f64() > self.seconds {
            Err(Stop::Time)
        } else {
            Ok(())
        }
    }
    pub(crate) fn count(&mut self) -> std::result::Result<(), Stop> {
        if self.iterations >= self.limit {
            return Err(Stop::Iterations);
        }
        self.time()?;
        self.iterations += 1;
        Ok(())
    }
}

/// Explicit matches own their column. The remaining free columns take
/// the unmatched rows in model order. Unmatched fixed columns have no row.
fn matching(p: &Problem, reporting: bool) -> Option<Vec<usize>> {
    let mut paired = vec![false; p.cols.len()];
    for j in p.rows.iter().filter_map(|r| r.pair) {
        if std::mem::replace(paired.get_mut(j)?, true) {
            return None;
        }
    }
    let mut free = (0..p.cols.len()).filter_map(|k| {
        let j = if reporting {
            p.mcp_columns.get(k).copied().unwrap_or(k)
        } else {
            k
        };
        let v = p.cols.get(j)?;
        (!paired[j] && v.lo != v.up).then_some(j)
    });
    p.rows
        .iter()
        .map(|r| r.pair.or_else(|| free.next()))
        .collect()
}

/// The built-in search follows the equations as written, but IPOPT gets
/// the folded ones. With lost digits, a solution of the folded ones
/// fails the check in finish though the model has another.
fn same_system(p: &Problem, x: &[f64], line: usize) -> bool {
    let mut q = p.clone();
    for r in &mut q.rows {
        r.sense = "e";
    }
    crate::nonlinear::compile(q.cols.len(), &q.rows, line).is_ok_and(|mut graph| {
        quadratic::unchanged(&q, &mut graph, x, quadratic::Claim::Infeasible) == Some(true)
    })
}

fn finish(p: &Problem, s: &Solve, x: Vec<f64>, status: u8, iterations: i32) -> Result<Solution> {
    let verified = certificate::solved(p, &x);
    let unproven = !verified && certificate::unproven(p, &x);
    let (model_status, solve_status) = if verified {
        (1, 1)
    } else if unproven
        || status == 1 && (gradient::misled(p, &x) || certificate::within_tolerance(p, &x))
    {
        (7, 4)
    } else if status == 1 {
        (5, 1)
    } else {
        (6, status)
    };
    let pairs =
        matching(p, true).ok_or_else(|| Diagnostic::gap(s.line, "incomplete MCP matching"))?;
    let mut reduced = vec![0.; p.cols.len()];
    let mut levels = Vec::with_capacity(p.rows.len());
    let mut duals = Vec::with_capacity(p.rows.len());
    for (r, j) in p.rows.iter().zip(pairs) {
        let f = r
            .middle(&x)
            .or_else(|| r.residual(&x).ok())
            .unwrap_or(f64::NAN);
        reduced[j] = f;
        levels.push(f + r.rhs);
        duals.push(x[j]);
    }
    let mut out = Solution {
        solver: "mcp".into(),
        model_status,
        solve_status,
        iterations,
        primal: x,
        reduced,
        levels,
        duals,
        ..Default::default()
    };
    if unproven {
        out.unconfirmed(
            "whether this is a solution cannot be shown to 1e-6, because terms are too large or \
             cancel, or a function jumps: scale the model",
        );
    }
    Ok(out)
}

pub fn solve(p: &Problem, s: &Solve, requested: &str) -> Result<Solution> {
    let mut result = search(p, s, requested)?;
    if result.model_status != 1 {
        return Ok(result);
    }
    // The verdict stays if there is a solution next to the point. Only the
    // numbers get closer to it.
    if let Some((root, steps)) = complementarity::refined(p, &result.primal, s.line)
        && certificate::solved(p, &root)
    {
        let steps = result.iterations.saturating_add(steps);
        result = Solution {
            solver: result.solver,
            message: result.message,
            ..finish(p, s, root, 1, steps)?
        };
    }
    if result.model_status == 1 && complementarity::rough(p, &result.primal) {
        (result.model_status, result.solve_status) = (7, 4);
        result.message = crate::nonlinear::newton::ROUGH.into();
    }
    Ok(result)
}

/// The solution as the solvers leave it.
pub(crate) fn search(p: &Problem, s: &Solve, requested: &str) -> Result<Solution> {
    let started = std::time::Instant::now();
    let fallback = requested == "auto" && opengams_native::nonlinear::available();
    let direct = requested == "ipopt" || fallback && p.rows.len() > 500;
    let seconds = p.options.get("reslim").copied().unwrap_or(60.);
    let limit = p.options.get("iterlim").copied().unwrap_or(100000.) as i32;
    let budget = Budget::new(if fallback { 0.5 * seconds } else { seconds }, limit);
    if p.cols.iter().any(|v| v.lo > v.up) {
        return Ok(Solution {
            solver: if direct { "ipopt" } else { "mcp" }.into(),
            solve_status: 1,
            model_status: 5,
            ..Default::default()
        });
    }
    let x = p
        .cols
        .iter()
        .map(|v| v.initial.max(v.lo).min(v.up))
        .collect::<Vec<_>>();
    if certificate::solved(p, &x) {
        let mut result = finish(p, s, x, 1, 0)?;
        if direct {
            result.solver = "ipopt".into();
        }
        return Ok(result);
    }
    let mut root = None;
    if requested == "auto" {
        // Between its bounds a column meets its row as an equation.
        let open = |r: &&crate::generate::Row| r.pair.is_none_or(|j| p.cols[j].lo != p.cols[j].up);
        let rows = p.rows.iter().filter(open);
        if let Some((Some(point), steps)) =
            crate::nonlinear::newton::root(p, rows, s.line, x.clone())
            && certificate::solved(p, &point)
        {
            root = Some((point, steps));
        }
    }
    let result = general(p, s, x, started, budget, (direct, fallback));
    // With several solutions, the one of the general search stands. Newton's
    // steps ignore the bounds, so they can pass it by.
    if result.as_ref().is_ok_and(|first| first.model_status == 1) {
        return result;
    }
    let Some((root, steps)) = root else {
        return result;
    };
    let mut result = finish(p, s, root, 1, steps)?;
    result.message = crate::nonlinear::newton::message(steps);
    if direct {
        result.solver = "ipopt".into();
    }
    Ok(result)
}

/// The search for a solution where some columns are at a bound.
fn general(
    p: &Problem,
    s: &Solve,
    x: Vec<f64>,
    started: std::time::Instant,
    budget: Budget,
    (direct, fallback): (bool, bool),
) -> Result<Solution> {
    let seconds = p.options.get("reslim").copied().unwrap_or(60.);
    let limit = budget.limit;
    let attempt = |used: i32| -> Result<_> {
        let (point, stop, total, infeasible) = complementarity::candidate(p, s, &x, started, used)?;
        let mut result = finish(p, s, point, stop, total)?;
        result.solver = "ipopt".into();
        let no_solution = result.model_status == 5;
        if no_solution || direct && result.solve_status == 4 {
            // IPOPT can stop short of a solution, and it gets the folded
            // equations, which can have lost one. The built-in search follows
            // them as written, from the start of the model unless it has
            // already failed there.
            let left = Budget::new(
                seconds - started.elapsed().as_secs_f64(),
                limit.saturating_sub(result.iterations),
            );
            let from = if direct { &x } else { &result.primal };
            let end = (p.rows.len() <= SEARCH)
                .then(|| newton::candidate(p, from.clone(), left))
                .flatten();
            if let Some(end) = &end
                && certificate::solved(p, &end.point)
            {
                let used = result.iterations.saturating_add(end.iterations);
                result = finish(p, s, end.point.clone(), 1, used)?;
                result.solver = "ipopt".into();
            } else if no_solution
                && !end.is_some_and(|end| end.violated)
                && !(infeasible && same_system(p, &result.primal, s.line))
            {
                (result.model_status, result.solve_status) = (7, 4);
            }
        }
        Ok(result)
    };
    if direct {
        return attempt(budget.iterations);
    }
    if p.rows.len() > SEARCH {
        return Err(Diagnostic::missing(
            s.line,
            "built-in MCP search size limit",
        ));
    }
    let end = newton::candidate(p, x.clone(), budget)
        .ok_or_else(|| Diagnostic::gap(s.line, "incomplete MCP system"))?;
    let iterations = end.iterations;
    let mut result = finish(p, s, end.point, end.stop, iterations)?;
    if result.model_status == 5 && !end.violated {
        (result.model_status, result.solve_status) = (7, 4);
    }
    if fallback
        && result.model_status != 1
        && result.solve_status != 2
        && iterations < limit
        && started.elapsed().as_secs_f64() < seconds
        && let Some(second) = decided(attempt(iterations))?
    {
        if second.model_status == 1 || matches!(second.solve_status, 2 | 3) {
            return Ok(second);
        }
        result.iterations = second.iterations;
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn cancelled_fixed_column_retains_its_reported_precision() {
        let source = "variables x,y; y.fx=-1; x.lo=-2;x.up=2;x.l=0.1; equation e; e..x+y-y=e=eps; model m/e.x/; solve m using mcp;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["reduced_costs"], json!(["EPS"]), "{out}");
    }
    #[test]
    fn coupled_rows_refined_to_exact_bounds() {
        let text = "positive variables x,y; equations e,f; e..x+y=g=3; f..2*x+y=g=4; model m/e.x,f.y/; option mcp=mcp; solve m using mcp;";
        let out = run(&Job {
            source: text.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 1, "{out}");
        let v = &out["solves"][0]["primal"];
        let (x, y) = (v[0].as_f64().unwrap(), v[1].as_f64().unwrap());
        assert!(x >= 0. && y >= 0. && x + y >= 3. - 1e-9 && 2. * x + y >= 4. - 1e-9);
        assert!(x == 0. || (x + y - 3.).abs() < 1e-9);
        assert!(y == 0. || (2. * x + y - 4.).abs() < 1e-9);
    }
    #[test]
    fn a_lost_constant_does_not_make_a_solvable_equation_infeasible() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        // As written x=1 solves the first row, which IPOPT cannot see. The
        // last two have no solution.
        for (kind, row, solver, status) in [
            ("free", "x=e=(1e16+1)-1e16", "ipopt", 1),
            ("free", "x=e=(1e16+1)-1e16", "mcp", 1),
            ("free", "x=e=-1-sqr(x)+x", "ipopt", 5),
            ("positive", "-x=n=(1e16+1)-1e16", "ipopt", 5),
        ] {
            let out = run(&Job {
                source: format!(
                    "{kind} variable x; equation e; e.. {row}; model m/e.x/;
                     option mcp={solver}; solve m using mcp;"
                ),
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], status, "{out}");
        }
    }

    #[test]
    fn a_point_that_passes_in_tiny_units_moves_to_the_solution() {
        // Every start passes the absolute check. The solution is q = u and
        // p = 1; the last row holds w at its bound.
        for (option, solve) in [
            ("cns=ipopt", "using cns"),
            ("cns=mcp", "using cns"),
            ("nlp=ipopt", "using nlp min z"),
        ] {
            let source = format!(
                "variables z,q,p; equations s,d,o; s.. q =e= 1e-8*p**0.8; d.. q =e= 1e-8*p**(-0.7);
                 o.. z =e= 1; p.lo=0.001; q.l=1.1e-8; p.l=1.1; model m/all/; option {option}; solve m {solve};"
            );
            let out = run(&Job {
                source,
                ..Default::default()
            });
            let s = &out["solves"][0];
            if s.is_null() {
                continue; // not installed
            }
            assert!(
                [2, 16].contains(&s["model_status"].as_i64().unwrap()),
                "{out}"
            );
            let columns = s["columns"].as_array().unwrap();
            let at = |name: &str| columns.iter().position(|c| c[0] == name).unwrap();
            let level = |name: &str| s["primal"][at(name)].as_f64().unwrap();
            assert!((level("p") - 1.).abs() < 1e-6, "{option}: {out}");
            assert!((level("q") * 1e8 - 1.).abs() < 1e-6, "{option}: {out}");
        }
        for unit in ["1e-9", "1e-7", "1e-4"] {
            for (off, solver) in [("1.1", "default"), ("1.1", "ipopt"), ("1", "default")] {
                let source = format!(
                    "scalar u /{unit}/; variables q,p; positive variable w; equations s,d,b;
                     s.. q =e= u*p**0.8; d.. q =e= u*p**(-0.7); b.. w =g= -1; p.lo=0.001;
                     q.l=u*{off}; p.l=1; model m/s.q,d.p,b.w/; option mcp={solver}; solve m using mcp;"
                );
                let out = run(&Job {
                    source,
                    ..Default::default()
                });
                let s = &out["solves"][0];
                if solver == "ipopt" && s.is_null() {
                    continue; // not installed
                }
                assert_eq!(s["model_status"], 1, "{out}");
                let level = |j: usize| s["primal"][j].as_f64().unwrap();
                let u: f64 = unit.parse().unwrap();
                assert!(
                    (level(0) / u - 1.).abs() < 1e-6,
                    "{unit} {off} {solver}: {out}"
                );
                assert!((level(1) - 1.).abs() < 1e-6 && level(2) == 0., "{out}");
            }
        }
    }

    #[test]
    fn a_tiny_column_leaves_a_bound_chosen_too_early() {
        // The start of b is far off, which first puts a at 0. The only
        // solution is a = b = u/2.
        for unit in ["1e-7", "1e-9", "1e-13"] {
            let out = run(&Job {
                source: format!(
                    "scalar u /{unit}/; positive variables a,b; equations e,f; e.. a+b =g= u;
                     f.. b =g= u/2; a.l=u/2; b.l=3*u; model m/e.a,f.b/; solve m using mcp;"
                ),
                ..Default::default()
            });
            let s = &out["solves"][0];
            assert_eq!(s["model_status"], 1, "{out}");
            let u: f64 = unit.parse().unwrap();
            for j in 0..2 {
                let level = s["primal"][j].as_f64().unwrap();
                assert!((level / u - 0.5).abs() < 1e-6, "{unit}: {out}");
            }
        }
    }

    #[test]
    fn a_tiny_point_far_from_its_equations_is_no_solution() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        // Newton's method cannot improve q, because both rows have the same
        // slopes there. Its right value is 1e-8.
        let rows = "a.. q =e= 1e-8*p; b.. q =e= 1e-8*(p + sqr(p-1)); p.l=1; q.l=1.1e-8;";
        for rest in [
            "model m/a.q,b.p/; solve m using mcp;",
            "model m/all/; option cns=mcp; solve m using cns;",
            "model m/all/; solve m using cns;",
            "variable z; equation o; o.. z =e= 0; model m/all/; option nlp=ipopt;
             solve m using nlp min z;",
        ] {
            let out = run(&Job {
                source: format!("positive variables p,q; equations a,b; {rows} {rest}"),
                ..Default::default()
            });
            let s = &out["solves"][0];
            let columns = s["columns"].as_array().unwrap();
            let q = columns.iter().position(|c| c[0] == "q").unwrap();
            let right = (s["primal"][q].as_f64().unwrap() / 1e-8 - 1.).abs() < 5e-3;
            assert!(right || s["model_status"] == 7, "{rest}: {out}");
        }
    }

    #[test]
    fn quantities_at_zero_keep_their_verdict_without_a_fixed_price_level() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        // One equation of the economy repeats the others, so full Newton
        // steps do not exist. b and c are 0 in every solution. The solvers
        // end next to 0, which misses the row of c by most of its terms.
        for seed in [615, 2826, 41] {
            for solve in [
                "model m/inc.y,mk.p,z1.b,z2.c/; solve m using mcp;",
                "model m/all/; solve m using cns;",
            ] {
                let out = run(&Job {
                    source: format!(
                        "set i/1*4/; alias(i,j); parameters e(i,j),a(i,j),t(i); option seed={seed};
                         e(i,j)=uniform(1,9)*100; a(i,j)=uniform(.2,1); t(i)=sum(j,a(i,j));
                         a(i,j)=a(i,j)/t(i); variables p(i),y(i),b,c; p.lo(i)=1e-6;
                         equations inc(i),mk(i),z1,z2; inc(i)..y(i)=e=sum(j,p(j)*e(i,j));
                         mk(i)..sum(j,a(j,i)*y(j))=e=p(i)*sum(j,e(j,i));
                         z1..b=e=0.2*c*p('1'); z2..c*p('1')=e=0.3*c*p('2');
                         p.l(i)=1+0.05*uniform(-1,1); y.l(i)=sum(j,p.l(j)*e(i,j)); b.l=5; c.l=-5;
                         {solve}"
                    ),
                    ..Default::default()
                });
                let s = &out["solves"][0];
                assert!(s["model_status"] == 1 || s["model_status"] == 16, "{out}");
                for (column, x) in s["columns"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .zip(s["primal"].as_array().unwrap())
                {
                    let x = x.as_f64().unwrap();
                    match column[0].as_str().unwrap() {
                        "b" | "c" => assert!(x.abs() < 1e-13, "{out}"),
                        // IPOPT ends at this level, far from the start. The
                        // last steps stay there.
                        "p" if seed == 2826 && solve.ends_with("cns;") => {
                            assert!(x > 50. && x < 75., "{out}");
                        }
                        _ => {}
                    }
                }
            }
        }
    }

    #[test]
    fn an_unused_tax_keeps_its_verdict_at_a_high_price_level() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        // The government g and the savings sv are 0. IPOPT ends at prices
        // near 1e4, where 0 is only known to 1e-12.
        let out = run(&Job {
            source: "positive variables p1,p2,p3,p4,p5,w,r,x1,x2,x3,x4,x5;
                     variables y1,y2,g,sv;
                     equations q_x1,q_x2,q_x3,q_x4,q_x5,q_p1,q_p2,q_p3,q_p4,q_p5,q_w,q_r,q_y1,q_y2,q_g,q_sv;
                     q_x1.. 1.198*w**0.617*r**0.383-p1*(1-(0.0)) =g= 0;
                     q_x2.. 0.931*w**0.619*r**0.381-p2*(1-(0.0)) =g= 0;
                     q_x3.. 0.574*w**0.642*r**0.358-p3*(1-(0.0)) =g= 0;
                     q_x4.. 1.217*w**0.381*r**0.619-p4*(1-(0.0)) =g= 0;
                     q_x5.. 1.563*w**0.514*r**0.486-p5*(1-(0.0)) =g= 0;
                     q_p1.. p1*(x1)-(0.269763529933353*(1-(0.0))*(1-(0.0))*y1+0.2879427484394297*(1-(0.0))*(1-(0.0))*y2+0.1511465602356007*g+0.2053902270266446*sv) =g= 0;
                     q_p2.. p2*(x2)-(0.228324610909296*(1-(0.0))*(1-(0.0))*y1+0.2603089700727189*(1-(0.0))*(1-(0.0))*y2+0.27409801019678426*g+0.20459590869341307*sv) =g= 0;
                     q_p3.. p3*(x3)-(0.2949231313805282*(1-(0.0))*(1-(0.0))*y1+0.20437490880543932*(1-(0.0))*(1-(0.0))*y2+0.19879293953570185*g+0.14682344392848476*sv) =g= 0;
                     q_p4.. p4*(x4)-(0.09907520064006738*(1-(0.0))*(1-(0.0))*y1+0.1435563105441791*(1-(0.0))*(1-(0.0))*y2+0.30773580061409284*g+0.2880213199013512*sv) =g= 0;
                     q_p5.. p5*(x5)-(0.1079135271367554*(1-(0.0))*(1-(0.0))*y1+0.10381706213823289*(1-(0.0))*(1-(0.0))*y2+0.06822668941782037*g+0.15516910045010635*sv) =g= 0;
                     q_w.. 0.994*w-(0.617*1.198*w**0.617*r**0.383*x1+0.619*0.931*w**0.619*r**0.381*x2+0.642*0.574*w**0.642*r**0.358*x3+0.381*1.217*w**0.381*r**0.619*x4+0.514*1.563*w**0.514*r**0.486*x5) =g= 0;
                     q_r.. 0.9570000000000001*r-(0.383*1.198*w**0.617*r**0.383*x1+0.381*0.931*w**0.619*r**0.381*x2+0.358*0.574*w**0.642*r**0.358*x3+0.619*1.217*w**0.381*r**0.619*x4+0.486*1.563*w**0.514*r**0.486*x5) =g= 0;
                     q_y1.. y1-(0.13999999999999999*w+0.169*r) =e= 0;
                     q_y2.. y2-(0.854*w+0.788*r) =e= 0;
                     q_g.. g-((0.0)*p1*x1+(0.0)*p2*x2+(0.0)*p3*x3+(0.0)*p4*x4+(0.0)*p5*x5+(0.0)*y1+(0.0)*y2) =e= 0;
                     q_sv.. sv-((0.0)*(1-(0.0))*y1+(0.0)*(1-(0.0))*y2) =e= 0;
                     p1.lo=1e-06;p1.l=1.2896961238520717;p2.lo=1e-06;p2.l=1.0393638674161156;p3.lo=1e-06;p3.l=0.569783489204321;p4.lo=1e-06;p4.l=0.96583797026408;p5.lo=1e-06;p5.l=1.5987136221211466;w.lo=1e-06;w.l=0.9015915956247867;r.lo=1e-06;r.l=0.777395825569189;x1.l=0.447722104380279;x2.l=0.5038210006670962;x3.l=0.6264028286550536;x4.l=0.2677802880650172;x5.l=0.1138659219984538;y1.l=0.2923166618201834;y2.l=1.3133169106060738;g.l=0.15000000000000002;sv.l=0.03;
                     model m/q_x1.x1,q_x2.x2,q_x3.x3,q_x4.x4,q_x5.x5,q_p1.p1,q_p2.p2,q_p3.p3,q_p4.p4,q_p5.p5,q_w.w,q_r.r,q_y1.y1,q_y2.y2,q_g.g,q_sv.sv/; option reslim=4,mcp=ipopt; solve m using mcp;"
                .into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 1, "{out}");
    }

    #[test]
    fn a_point_at_the_bounds_does_not_count_for_its_small_units() {
        // Right is x = (1, 2) in units of 1e-11. At 0 the second row is
        // -6e-12, which only the absolute check accepts.
        let out = run(&Job {
            source: "positive variables x1,x2; equations e1,e2; x1.l=1e-11; x2.l=8.83e-12;
                     e1.. 1.2*x1-2*x2+2.8e-11 =n= 0; e2.. 1.6*x1-0.5*x2-6e-12 =n= 0;
                     model m/e1.x1,e2.x2/; solve m using mcp;"
                .into(),
            ..Default::default()
        });
        let s = &out["solves"][0];
        let x1 = s["primal"][0].as_f64().unwrap_or(0.);
        assert!(
            s["model_status"] != 1 || (x1 - 1e-11).abs() < 1e-14,
            "{out}"
        );
    }

    #[test]
    fn a_tiny_row_that_holds_exactly_at_a_bound_does_not_stop_the_refinement() {
        // The row of a column at its bound holds as an equation. Rounding
        // decides on which side it is.
        for (source, right) in [
            (
                "positive variables x1,x2; equations e1,e2; x2.l=2.0019287e-8;
                 e1.. -1.5*x1-0.6*x2 =n= -1.2e-8; e2.. 0.4*x1-1.9*x2 =n= -3.8e-8;",
                vec![0., 0.2],
            ),
            (
                "positive variables x1,x2,x3,x4; equations e1,e2,e3,e4;
                 x1.l=9.188e-11; x2.l=4.627e-11; x3.l=7.0036e-8; x4.l=1.200473e-7;
                 e1.. 1.4*x1-1.5*x2 =n= 0; e2.. 1.5*x2+0.2*x3-0.5*x4 =n= -4.6e-8;
                 e3.. -2*x1-0.6*x2+2.5*x3+0.2*x4 =n= 1.99e-7;
                 e4.. 0.5*x1+0.4*x2+0.6*x3+x4 =n= 1.62e-7;",
                vec![0., 0., 0.7, 1.2],
            ),
            // Here a column that is kept at its bound too early is in the way.
            (
                "positive variables x1,x2,x3,x4; equations e1,e2,e3,e4;
                 x1.up=3e-7; x2.up=1e-7; x1.l=2.5003819387656474e-7;
                 x2.l=9.124787241409349e-9; x3.l=1.2802113364052238e-7;
                 x4.l=5.61166075593018e-8;
                 e1.. x1-1.9*x2-1.2*x3-2*x4 =n= -8e-9;
                 e2.. 1.9*x2-0.3*x3+1.3*x4 =n= 2.34e-7;
                 e3.. 1.3*x2+x3+1.4*x4 =n= 3.66e-7;
                 e4.. (1.1*x3+2.2*x4-3.96e-7)*(1+sqr(x4/1e-7)) =n= 0;",
                vec![3., 0.6, 1.2, 1.2],
            ),
        ] {
            let pairs = (1..=right.len()).map(|i| format!("e{i}.x{i}"));
            let pairs = pairs.collect::<Vec<_>>().join(",");
            let out = run(&Job {
                source: format!("{source} model m/{pairs}/; solve m using mcp;"),
                ..Default::default()
            });
            let s = &out["solves"][0];
            assert_eq!(s["model_status"], 1, "{out}");
            for (name, level) in s["columns"]
                .as_array()
                .unwrap()
                .iter()
                .zip(s["primal"].as_array().unwrap())
            {
                let i: usize = name[0].as_str().unwrap()[1..].parse().unwrap();
                let level = level.as_f64().unwrap_or(0.);
                assert!((level / 1e-7 - right[i - 1]).abs() < 1e-6, "{out}");
            }
        }
    }

    #[test]
    fn a_misfit_below_the_digits_of_the_row_counts_as_solved() {
        for source in [
            "variable x; equation e; e.. exp(x) - 1 =n= 0; x.l=-720; model m/e.x/;",
            "positive variables p,y; equations e,f; p.l=0.5; p.up=8; y.l=0.001;
             e.. 1e-8*(p-1) + (y-0.001) + (1e16+1-1e16-1)*sqr(p) =e= 0;
             f.. y =e= 0.001; model m/e.p,f.y/;",
            // Ends some 1e-143 beside 0.
            "variable x; equation e; e.. x/3 =e= 0; x.lo=-2; x.up=2; x.l=0.48; model m/e.x/;",
        ] {
            let out = run(&Job {
                source: format!("{source} solve m using mcp;"),
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], 1, "{out}");
        }
    }

    #[test]
    fn a_tiny_column_beside_a_large_one_still_leaves_its_bound() {
        // The solution is x = 1e-8. That is no rounding error beside 1e4.
        let out = run(&Job {
            source: "positive variables x,y,z; equations e1,e2,e3;
                     y.l=10000.00000003; z.l=1.1e-8;
                     e1.. x+y =n= 10000+1e-8; e2.. y =n= 10000; e3.. z =n= 1e-8;
                     model m/e1.x,e2.y,e3.z/; solve m using mcp;"
                .into(),
            ..Default::default()
        });
        let s = &out["solves"][0];
        assert_eq!(s["model_status"], 1, "{out}");
        let x = s["primal"][0].as_f64().unwrap_or(0.);
        assert!((x / 1e-8 - 1.).abs() < 1e-3, "{out}");
    }

    #[test]
    fn a_dropped_column_that_cancels_leaves_the_solution() {
        if !opengams_native::precise::available() {
            return;
        }
        // The solution is y = sqrt(2) and s = 1 for any w. In the last row
        // only rounding drops w, so nothing is proven, not even status 5.
        for (term, fixed, solved) in [
            ("r*w-w", 1., true),
            ("2*w-r*w", 2., true),
            ("w*r/4-w/2", 2., true),
            ("y*(r*w-w)", 1., true),
            ("sqrt(y+r*w-w)-sqrt(y)", 1., true),
            // The factor 0 is a product or a power, as in FD*WF*WD.
            ("sqrt(y)*(r*r*w)", 0., true),
            ("sqrt(y+r*r*w)-sqrt(y)", 0., true),
            ("r**1.5*w", 0., true),
            ("w**r-1", 0., true),
            ("r**1.5*w-w", 1., true),
            ("sqrt(3)*y-sqrt(3)*y+r*w", 0., true),
            // The factor is a function that is 0 at the fixed value.
            ("sqr(r)*w", 0., true),
            ("w*abs(r)*y", 0., true),
            ("min(r,0)*w", 0., true),
            ("max(r,-1)*w", 0., true),
            ("signpower(r,1.5)*w", 0., true),
            ("(sqr(r)-4)*y*w", 2., true),
            ("log(r)*w", 1., true),
            ("entropy(r)*w", 1., true),
            ("sqr(1e-200*r)*w", 1., false),
            ("(exp(1e-17*r)-1)*w", 1., false),
            ("(sqrt(r)-1.4142135623730951)*w", 2., false),
            ("(1e16+1-1e16)*w", 1., false),
        ] {
            for (kind, pairs, done) in [("mcp", "e.y,f.s", 1), ("cns", "e,f", 16)] {
                let out = run(&Job {
                    source: format!(
                        "variables y,r,w,s; r.fx={fixed}; y.l=1; s.l=1; equations e,f;
                         e.. sqr(y)=e=2; f.. 0.2*s*y=e=0.2*y+{term};
                         model m/{pairs}/; m.holdfixed=1; solve m using {kind};"
                    ),
                    ..Default::default()
                });
                let status = out["solves"][0]["model_status"].as_i64().unwrap();
                assert!(
                    status == done || !solved && matches!(status, 7 | 12),
                    "{term}: {out}"
                );
            }
        }
    }

    #[test]
    fn a_zero_factor_does_not_hide_an_undefined_one() {
        // With q = -1 and o = 0 neither factor has a value.
        for term in [
            "r*log(q)*w",
            "(r/o)*w",
            "(r*(1/o))*w",
            "w*(r*q**0.5)",
            "abs(r)*log(q)*w",
        ] {
            let out = run(&Job {
                source: format!(
                    "variables y,r,w,q,o; r.fx=0; q.fx=-1; o.fx=0; y.l=1; equation e;
                     e.. sqr(y)=e=2+{term}; model m/e.y/; m.holdfixed=1;
                     solve m using mcp;"
                ),
                ..Default::default()
            });
            assert_ne!(out["solves"][0]["model_status"], 1, "{term}: {out}");
        }
    }

    #[test]
    fn a_row_without_a_value_is_an_error_unless_only_its_lost_term_has_none() {
        // 1e-300 is not lost: the row overflows for the solver as well.
        for (row, status) in [
            ("x=n=1e-150*1e-150*exp(x*1e6)", 6),
            ("x=n=2+(1e16+1-1e16)*log(x-1)", 7),
        ] {
            let out = run(&Job {
                source: format!(
                    "positive variable x; equation e; x.l=1; x.up=1; e.. {row};
                     model m/e.x/; option mcp=mcp; solve m using mcp;"
                ),
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], status, "{row}: {out}");
        }
    }

    #[test]
    fn a_term_with_the_coefficient_0_is_not_evaluated() {
        // x('land') is fixed at 0, and its share d is 0 as well.
        let shares = |term: &str| {
            run(&Job {
                source: format!(
                    "set f/lab,land/; alias(f,g); parameter d(f)/lab 1,land 0/, q(f)/lab 60,land 0/;
                     positive variables x(f),w(f); equation foc(f); x.fx(f)=q(f); w.fx('land')=0;
                     w.l('lab')=1; foc(f)$q(f).. w(f)*60=e=sum(g,{term});
                     model m/foc.w/; m.holdfixed=1; solve m using mcp;"
                ),
                ..Default::default()
            })
        };
        for term in [
            "d(g)*x(g)**(-0.25)",
            "log(x(g))*d(g)",
            "d(g)/x(g)",
            "-d(g)*(2+1/x(g))+5*d(g)",
            "d(g)*log(q(g)*x(g))",
            "(1e16+1-1e16)*d(g)*log(q(g)*x(g))+d(g)",
        ] {
            let out = shares(term);
            assert_eq!(out["solves"][0]["model_status"], 1, "{term}: {out}");
        }
        // The same functions with a coefficient have no value.
        for term in ["x(g)**(-0.25)", "(d(g)+1)*log(x(g))", "d(g)+1/x(g)"] {
            let out = shares(term);
            assert!(out["error"].is_object(), "{term}: {out}");
        }
    }

    #[test]
    fn a_violation_below_the_tolerance_is_not_infeasible() {
        // No x solves the row, but its value at 0 is only 1e-8.
        for (gap, status) in [("1e-8", 7), ("1e-3", 5)] {
            let out = run(&Job {
                source: format!(
                    "variable x; equation e; x.l=0.1; e.. sqr(x)=e=-{gap}; model m/e.x/;
                     option mcp=mcp; solve m using mcp;"
                ),
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], status, "{out}");
        }
    }

    #[test]
    fn a_dropped_column_beside_a_constant_without_exact_value() {
        if !opengams_native::precise::available() {
            return;
        }
        // The row is linear, but sqrt(2) has no exact value.
        for (kind, pairs, done) in [("mcp", "e.y,f.s", 1), ("cns", "e,f", 16)] {
            let out = run(&Job {
                source: format!(
                    "variables y,r,w,s; r.fx=0; y.l=1; s.l=1; equations e,f;
                     e.. sqr(y)=e=2; f.. 2*s+0.1*y=e=sqrt(2)+0.7+r*w;
                     model m/{pairs}/; m.holdfixed=1; solve m using {kind};"
                ),
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], done, "{out}");
        }
    }

    #[test]
    fn search_limit_does_not_certify_an_unsolved_equation() {
        let src =
            "variable x; equation e; e..x=e=7; model m/e.x/; option iterlim=0; solve m using mcp;";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["solve_status"], 2, "{out}");
        assert_eq!(out["solves"][0]["model_status"], 6);
    }
    #[test]
    fn active_bound_redefines_a_row_and_reports_the_partner_level() {
        let out = run(&Job {
            source: "positive variable x; equation e; e..x=e=-2; model m/e.x/; solve m using mcp;"
                .into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 1, "{out}");
        assert_eq!(record["reduced_costs"], json!([2.0]));
        assert_eq!(record["duals"], json!([0.0]));
        assert_eq!(out["state"]["models"]["m"]["results"]["numredef"], 1.0);
    }
}
