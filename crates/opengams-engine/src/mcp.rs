//! Mixed complementarity problems. Solver candidates and the exact
//! complementarity certificate use separate representations of each row.
pub(crate) mod certificate;
use crate::ast::Solve;
use crate::error::{Diagnostic, Result};
use crate::generate::Problem;
use crate::results::Solution;

/// Explicit matches own their column. The remaining free columns take
/// the unmatched rows in model order. Unmatched fixed columns have no row.
fn matching(p: &Problem) -> Option<Vec<usize>> {
    let mut paired = vec![false; p.cols.len()];
    for j in p.rows.iter().filter_map(|r| r.pair) {
        if std::mem::replace(paired.get_mut(j)?, true) {
            return None;
        }
    }
    let mut free = p
        .cols
        .iter()
        .enumerate()
        .filter_map(|(j, v)| (!paired[j] && v.lo != v.up).then_some(j));
    p.rows
        .iter()
        .map(|r| r.pair.or_else(|| free.next()))
        .collect()
}

fn finish(p: &Problem, s: &Solve, x: Vec<f64>, status: u8, iterations: i32) -> Result<Solution> {
    let verified = certificate::solved(p, &x);
    let (model_status, solve_status) = if verified {
        (1, 1)
    } else if certificate::undecided(p, &x) {
        (7, 4)
    } else if status == 1 {
        (5, 1)
    } else {
        (6, status)
    };
    let pairs = matching(p).ok_or_else(|| Diagnostic::gap(s.line, "incomplete MCP matching"))?;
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
    Ok(Solution {
        solver: "mcp",
        model_status,
        solve_status,
        iterations,
        primal: x,
        reduced,
        levels,
        duals,
        ..Default::default()
    })
}

pub fn solve(p: &Problem, s: &Solve) -> Result<Solution> {
    if p.cols.iter().any(|v| v.lo > v.up) {
        return Ok(Solution {
            solver: "mcp",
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
        return finish(p, s, x, 1, 0);
    }
    Err(Diagnostic::gap(
        s.line,
        "MCP search from a non-solution start",
    ))
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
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
