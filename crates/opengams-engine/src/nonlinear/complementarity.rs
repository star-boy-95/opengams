//! An interior-point candidate for a mixed complementarity problem.
//! Minimize distance-to-bound times slack, then solve the implied
//! square system with active variables fixed exactly at their bounds.
//! Neither auxiliary problem is used to certify the original model.
use super::{Instant, System};
use crate::algebra::{Affine, Step};
use crate::arithmetic::Op;
use crate::ast::Solve;
use crate::error::Result;
use crate::generate::{Column, Problem, Row};
use crate::mcp::certificate;

fn auxiliary(p: &mut Problem, name: &str, lo: f64, initial: f64) -> usize {
    let j = p.cols.len();
    p.cols.push(Column {
        name: name.into(),
        key: Vec::new(),
        lo,
        up: f64::INFINITY,
        initial,
        integer: false,
    });
    j
}

fn equation(r: &Row) -> Row {
    Row {
        sense: "e",
        pair: None,
        ..r.clone()
    }
}

fn system(p: &Problem, x: &[f64]) -> Problem {
    let mut q = Problem {
        mcp_columns: Vec::new(),
        omitted: p.omitted.clone(),
        cols: p.cols.clone(),
        options: p.options.clone(),
        rows: Vec::with_capacity(p.rows.len()),
    };
    for (col, &value) in q.cols.iter_mut().zip(x) {
        col.initial = value;
    }
    q
}

fn gap(p: &Problem, x: &[f64], line: usize) -> (Problem, Option<usize>) {
    use Step::{Binary, Column, Number};
    let mut q = system(p, x);
    let mut products = vec![];
    let mut initial = 0.;
    for r in &p.rows {
        let mut row = equation(r);
        if let Some(j) = r.pair {
            let v = &p.cols[j];
            if v.lo == v.up {
                continue;
            }
            let value = r.evaluate(x).map_or(0., |at| r.accurate(x, &at));
            for (bound, lower) in [(v.lo, true), (v.up, false)] {
                if !bound.is_finite() {
                    continue;
                }
                let start = if lower { value } else { -value }.max(0.);
                let k = auxiliary(&mut q, "slack", 0., start);
                if let Some(ref mut a) = row.affine {
                    *a = std::mem::take(a).add(Affine::column(k), lower);
                } else {
                    row.folded
                        .extend([Column(k), Binary(if lower { Op::Sub } else { Op::Add })]);
                }
                let more = !products.is_empty();
                let distance = if lower {
                    products.extend([Column(j), Number(bound)]);
                    x[j] - bound
                } else {
                    products.extend([Number(bound), Column(j)]);
                    bound - x[j]
                };
                initial += distance * start;
                products.extend([Binary(Op::Sub), Column(k), Binary(Op::Mul)]);
                if more {
                    products.push(Binary(Op::Add));
                }
            }
        }
        q.rows.push(row);
    }
    if products.is_empty() {
        return (q, None);
    }
    let j = auxiliary(&mut q, "gap", f64::NEG_INFINITY, initial);
    products.insert(0, Column(j));
    products.push(Binary(Op::Sub));
    q.rows.push(Row {
        name: "gap".into(),
        key: vec![],
        sense: "e",
        expression: vec![],
        folded: products,
        level_shift: 0.,
        affine: None,
        rhs: 0.,
        line,
        pair: None,
    });
    (q, Some(j))
}

/// Whether IPOPT demonstrably saw another equation than the written one
/// at this point, because a constant cancels or is rounded away. Its
/// failure then says nothing about the model. The built-in solver reads
/// such a row as written, so its verdict does not need this.
pub(crate) fn misjudged(p: &Problem, x: &[f64]) -> bool {
    p.rows.iter().filter(|r| r.sense != "n").any(|r| {
        let seen = r.evaluate(x).map(|at| r.accurate(x, &at));
        let written = r.middle(x);
        seen.zip(written).is_some_and(|(a, b)| (a - b).abs() > 1e-9)
    })
}

type Active = Vec<(usize, bool)>;

fn reduced(p: &Problem, x: &[f64]) -> Option<(Problem, Active)> {
    let mut q = system(p, x);
    let mut active = vec![];
    for r in &p.rows {
        if r.pair.is_some_and(|j| q.cols[j].lo == q.cols[j].up) {
            continue;
        }
        let at = r.evaluate(x)?;
        if let Some(j) = r.pair {
            let norm = at
                .gradient
                .iter()
                .filter(|&(&k, _)| q.cols[k].lo != q.cols[k].up)
                .map(|(_, g)| g.abs())
                .fold(0., f64::max);
            let goal = x[j] - r.accurate(x, &at) / if norm == 0. { 1. } else { norm };
            let v = &mut q.cols[j];
            if goal <= v.lo || goal >= v.up {
                active.push((j, goal <= v.lo));
                v.initial = if goal <= v.lo { v.lo } else { v.up };
                v.lo = v.initial;
                v.up = v.initial;
                continue;
            }
        }
        let mut row = equation(r);
        let allowed = certificate::zero_tolerance(p, r, &at.gradient, x);
        let factor = (1e-6 / allowed).min(1e12);
        if factor > 1. {
            row.rhs *= factor;
            if let Some(a) = row.affine.take() {
                row.affine = Some(a.scaled(factor));
            } else {
                row.folded.insert(0, Step::Number(factor));
                row.folded.push(Step::Binary(Op::Mul));
            }
        }
        q.rows.push(row);
    }
    Some((q, active))
}

/// All attempts share the model's iteration limit and wall clock. Only
/// the first IPOPT exit code describes a failed sequence of refinements.
pub(crate) fn candidate(
    p: &Problem,
    s: &Solve,
    x: &[f64],
    started: Instant,
    mut iterations: i32,
) -> Result<(Vec<f64>, u8, i32)> {
    let mut points = vec![x.to_vec()];
    let mut tried = vec![];
    let mut first = None;
    let (mut model, mut objective) = gap(p, x, s.line);
    loop {
        let mut session = System::new(&model, s)?;
        session.problem.objective = objective.take().map(|j| (j, 1.));
        session.started = started;
        session.iterations = iterations;
        if session.problem.jacobian.is_empty() {
            break;
        }
        let start = model.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
        let run = session.candidate(&model, &start, false)?;
        first.get_or_insert(run.status);
        iterations = session.iterations;
        let mut point = run.primal;
        point.truncate(p.cols.len());
        if point.len() != p.cols.len() || !point.iter().all(|v| v.is_finite()) {
            break;
        }
        for (u, v) in point.iter_mut().zip(&p.cols) {
            *u = u.max(v.lo).min(v.up);
        }
        let next = reduced(p, &point);
        points.push(point);
        let Some((q, active)) = next else {
            break;
        };
        let fixed = q.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
        if certificate::solved(p, &fixed) {
            return Ok((fixed, 1, iterations));
        }
        points.push(fixed);
        if q.rows.is_empty()
            || tried.contains(&active)
            || tried.len() >= 5
            || iterations >= session.limit.iterations
            || session.remaining() <= 0.
        {
            break;
        }
        tried.push(active);
        model = q;
    }
    let status = match first.unwrap_or(0) {
        0..=2 => 1,
        -1 => 2,
        5 | -4 | -5 => 3,
        -10 => 6,
        -13 => 5,
        _ => 4,
    };
    let score = |point: &[f64]| certificate::failures(p, point).map_or(f64::INFINITY, |f| f.total);
    let best = points
        .into_iter()
        .rev()
        .map(|v| (score(&v), v))
        .min_by(|a, b| a.0.total_cmp(&b.0))
        .map_or_else(|| x.to_vec(), |(_, v)| v);
    Ok((best, status, iterations))
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    #[test]
    fn refine_at_upper_and_lower_bounds() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        let source = "variables x,y,z; x.lo=-2;x.up=2;y.lo=0;z.l=1;equations a,b,c; a..x=e=3;b..x+y=e=1;c..sqr(z)=e=4; model m/a.x,b.y,c.z/; option mcp=ipopt;solve m using mcp;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let s = &out["solves"][0];
        assert_eq!(s["solver"], "ipopt", "{out}");
        assert_eq!(s["model_status"], 1, "{out}");
        assert_eq!(s["primal"][0], 2.);
        assert_eq!(s["primal"][1], 0.);
        assert!((s["primal"][2].as_f64().unwrap().abs() - 2.).abs() < 1e-6);
    }

    #[test]
    fn a_constant_that_ipopt_cannot_see_leaves_no_verdict() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        for (row, solver, status) in [
            ("x =e= sqr((1e16+1)-1e16)", "ipopt", 7),
            ("x =e= sqr((1e16+1)-1e16)", "default", 1),
            ("sqr(x)+1 =e= 0", "ipopt", 5),
            ("sqr(x)+1+((1e16+1)-1e16) =e= 0", "default", 5),
        ] {
            let source = format!(
                "variable x; equation e; e.. {row}; model m/all/;
                 option mcp={solver}; solve m using mcp;"
            );
            let out = run(&Job {
                source,
                ..Default::default()
            });
            let s = &out["solves"][0];
            assert_eq!(s["model_status"], status, "{row} {solver}: {out}");
        }
    }
}
