//! The balances of an accounting matrix depend on each other: one of them
//! follows from the rest. Rounding alone decides whether IPOPT notices. If
//! it does not, its prices grow without limit, and it stops at a point that
//! is no optimum, or not at all, on one processor and not on another.
use super::{Problem, Result, Solution, Solve, stops_early};
use crate::IpoptTolerances;
use crate::error::decided;
use opengams_native::dense;
use std::collections::BTreeMap;

/// Find the equations that follow from others at the start and leave them
/// out. The check of the point sees all equations.
const OPTION: [&str; 2] = ["dependency_detector", "mumps"];
/// Larger dense decompositions would cost more than the solve.
const ROWS: usize = 500;
/// Without the dependent equations a hundred steps were always enough.
const STEPS: f64 = 300.;

/// Whether the usual search may have failed for dependent equations. Then
/// its prices are beyond what a model can mean, or a linear equation shows
/// the dependence.
pub(super) fn wanted(p: &Problem, first: &Solution) -> bool {
    let own = |(name, _): &(String, _)| name.eq_ignore_ascii_case(OPTION[0]);
    let steep = || first.duals.iter().any(|v| v.abs() > 1e10);
    !matches!(first.model_status, 1..=5)
        && first.solve_status != 3
        && !stops_early(p)
        && !p.ipopt.iter().any(own)
        && crate::proof::constant_objective(p).is_none()
        && (steep() || dependent(p))
}

fn limit(p: &Problem) -> f64 {
    p.options.get("iterlim").copied().unwrap_or(100_000.)
}

/// Whether the second search can come first without taking from the other
/// solvers what they need. They may use up every iteration.
pub(super) fn affordable(p: &Problem, first: &Solution) -> bool {
    limit(p) - f64::from(first.iterations) >= 20. * STEPS
}

/// Whether the objective looks like a sum of convex functions of one column
/// each, over linear equations. All optima are equally good then, and the
/// other solvers have nothing to add to a confirmed one. Elsewhere they may
/// lead to another solution, which has to stay. This chooses between points
/// and proves nothing.
pub(super) fn bowl(p: &Problem, s: &Solve, x: &[f64]) -> bool {
    let mut curved = p.rows.iter().filter(|r| r.affine.is_none());
    let (Some(row), None) = (curved.next(), curved.next()) else {
        return false;
    };
    let slope = |x: &[f64]| row.evaluate(x)?.gradient.get(&0).copied();
    let Some(slope) = slope(x).filter(|v| *v != 0.) else {
        return false;
    };
    let Ok(mut graph) = super::compile(x.len(), [row], row.line) else {
        return false;
    };
    let weight = if s.maximize { 1. } else { -1. } / slope;
    let mut values = vec![0.; graph.hessian_pattern().len()];
    let start = p.cols.iter().map(|c| c.initial.max(c.lo).min(c.up));
    let start = start.collect::<Vec<_>>();
    [0., 0.1, 0.5, 1.].into_iter().all(|t| {
        let at = x.iter().zip(&start).map(|(a, b)| a + t * (b - a));
        let at = at.collect::<Vec<_>>();
        graph.hessian(&at, &[weight], &mut values)
            && (graph.hessian_pattern().iter().zip(&values))
                .all(|(&[i, j], &v)| if i == j { v >= 0. } else { v == 0. })
    })
}

/// Whether a linear equation follows from others, up to rounding. This only
/// selects a search and proves nothing.
fn dependent(p: &Problem) -> bool {
    let mut columns = BTreeMap::<usize, Vec<(usize, f64)>>::new();
    let mut m = 0;
    for a in p.rows.iter().filter(|r| r.sense == "e") {
        let Some(a) = &a.affine else { continue };
        let free = |j: &usize| p.cols[*j].lo < p.cols[*j].up;
        let terms = a.terms.iter().filter(|(j, v)| free(j) && **v != 0.);
        let norm = terms.clone().map(|(_, v)| v * v).sum::<f64>().sqrt();
        if norm > 0. && norm.is_finite() {
            for (&j, v) in terms {
                columns.entry(j).or_default().push((m, v / norm));
            }
            m += 1;
        }
    }
    if !(2..=ROWS).contains(&m) {
        return false;
    }
    let mut products = vec![0.; m * m];
    for column in columns.values() {
        for &(i, a) in column {
            for &(k, b) in column {
                products[i * m + k] += a * b;
            }
        }
    }
    dense::symmetric(products, m).is_ok_and(|s| s.values.first().is_some_and(|&v| v < 1e-12))
}

/// Search again from the same start without the dependent equations. The
/// point passes the same checks as
/// any other one. Without a confirmed minimum the first result stands, with
/// the iterations of both.
pub(super) fn again(
    p: &Problem,
    s: &Solve,
    targets: Option<IpoptTolerances>,
    first: &mut Solution,
    seconds: f64,
) -> Result<Option<Solution>> {
    let steps = (limit(p) - f64::from(first.iterations)).min(STEPS);
    if steps < 1. || seconds <= 0. {
        return Ok(None);
    }
    let mut next = p.clone();
    next.ipopt.push((OPTION[0].into(), OPTION[1].into()));
    next.options.insert("iterlim".into(), steps);
    next.options.insert("reslim".into(), seconds);
    let Some(found) = decided(super::scaling::decide(&next, s, false, targets, false))? else {
        return Ok(None);
    };
    let mut second = found.result;
    first.iterations = first.iterations.saturating_add(second.iterations);
    if second.model_status != 2 || found.flat || found.disputed {
        return Ok(None);
    }
    second.iterations = first.iterations;
    Ok(Some(second))
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};

    fn solve(source: &str) -> Option<serde_json::Value> {
        (opengams_native::nonlinear::available() && opengams_native::precise::available()).then(
            || {
                run(&Job {
                    source: source.into(),
                    ..Default::default()
                })
            },
        )
    }

    #[test]
    fn an_accounting_matrix_in_large_units_is_balanced() {
        let source = "set i /a1*a4/; alias(i,j); parameter t(i,j) /a1.a2 78.8, a1.a3 189.1,
            a1.a4 147, a2.a3 107.3, a2.a4 33.9, a3.a2 229.8, a3.a4 185.4, a4.a2 66.2, a4.a1 280.4/;
            t(i,j)=t(i,j)*1e3; positive variable x(i,j); variable z; equations b(i),g,o;
            b(i).. sum(j$t(i,j),x(i,j))=e=sum(j$t(j,i),x(j,i));
            g.. sum((i,j)$t(i,j),x(i,j))=e=sum((i,j),t(i,j));
            o.. z=e=sum((i,j)$t(i,j),x(i,j)*log(x(i,j)/t(i,j)));
            x.l(i,j)=t(i,j); x.lo(i,j)$t(i,j)=0.001*t(i,j); option iterlim=20000;
            model m/b,o/; solve m using nlp min z;";
        if let Some(out) = solve(source) {
            assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
            let z = out["solves"][0]["objective"].as_f64().unwrap();
            assert!((z + 461216.06715862).abs() < 1e-4, "{z}");
        }
    }

    #[test]
    fn a_long_regression_is_confirmed() {
        let source = "set i /1*150/; parameters t(i),y(i); t(i)=0.05*(ord(i)+3); option seed=7;
            y(i)=round(8*exp(-0.9*t(i))+1.5+normal(0,0.15),3);
            variables a,b,c,s; equation o; o.. s=e=sum(i,sqr(y(i)-(a*exp(-b*t(i))+c)));
            a.l=6; b.l=1; c.l=1; b.lo=0.01; b.up=20;
            model m/all/; option nlp=auglag; solve m using nlp min s;";
        if let Some(out) = solve(source) {
            assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
            let b = out["solves"][0]["primal"][2].as_f64().unwrap();
            assert!((b - 0.9).abs() < 0.1, "{b}");
        }
    }
}
