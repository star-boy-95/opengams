//! Which equation is to blame if a solve gives no solution. These words
//! never change a verdict.
use super::Solution;
use crate::generate::{Problem, Row, full};
use crate::proof::row_changed;
use crate::runtime::Runtime;
use std::cell::OnceCell;

/// Whether floats give a nonlinear row another value than its source has,
/// by more than the tolerance for a violation.
fn differs(row: &Row, x: &[f64]) -> bool {
    let (Ok(seen), Some([lo, hi])) = (row.residual(x), row.interval(x)) else {
        return false;
    };
    let gap = (lo - seen).max(seen - hi);
    gap.is_finite() && gap > 1e-6 * seen.abs().max(1.)
}

/// Rows that floats give other coefficients or another value.
fn misjudged<'a>(p: &'a Problem, x: &'a [f64]) -> impl Iterator<Item = &'a Row> {
    let start: Vec<_> = p
        .cols
        .iter()
        .map(|v| if v.initial == 0. { 1. } else { v.initial })
        .zip(&p.cols)
        .map(|(x, v)| x.max(v.lo).min(v.up))
        .collect();
    let origin = OnceCell::new();
    let solved = x.len() == p.cols.len();
    p.rows.iter().filter(move |row| {
        if row.sense == "n" {
            false
        } else if row.affine.is_some() {
            row_changed(p, row, x, &origin).unwrap_or(false)
        } else {
            differs(row, &start) || solved && differs(row, x)
        }
    })
}

impl Runtime<'_> {
    /// The result with the reason why it is no solution, if one is known.
    pub(super) fn explained(&self, kind: &str, p: &Problem, result: &Solution) -> Option<Solution> {
        if !result.silent() || result.asked.is_some() || matches!(kind, "mcp" | "cns") {
            return None;
        }
        let name = |row: &Row| full(&self.labels, &row.name, &row.key);
        let feasible = matches!(result.model_status, 1 | 2 | 8 | 16);
        // Options for IPOPT itself may let it leave the bounds.
        let reason = if !feasible
            && matches!(kind, "nlp" | "dnlp")
            && p.ipopt.is_empty()
            && let Some(row) = crate::nonlinear::unreachable(p)
        {
            format!(
                "the model has no solution: {} cannot hold within the bounds of its variables",
                name(row)
            )
        } else if (result.model_status, result.solve_status) == (7, 4) {
            let rows: Vec<_> = misjudged(p, &result.primal).take(5).map(name).collect();
            if rows.is_empty() {
                return None;
            }
            format!(
                "{}: constants cancel or are rounded away, so the solver did not see the equation \
                 as written: scale the model, or give its variables bounds",
                rows.join(", ")
            )
        } else {
            return None;
        };
        let mut result = result.clone();
        result.message = format!("{}{}; {reason}", result.message, result.ending());
        Some(result)
    }
}

#[cfg(test)]
mod tests {
    fn message(source: &str) -> String {
        let out = crate::run(&crate::Job {
            source: source.into(),
            options: crate::Options {
                output: crate::Output::Summary,
                ..Default::default()
            },
        });
        out["solves"][0]["message"].as_str().unwrap().to_owned()
    }

    #[test]
    fn a_lost_constant_is_named() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        let lost = "((1e16+1)-1e16)*(1-x)";
        for (row, kinds) in [
            (format!("x =g= {lost}"), &["lp", "mip", "nlp", "qcp"][..]),
            (format!("x*abs(x) =g= 3+3*{lost}"), &["nlp"]),
        ] {
            for kind in kinds {
                let text = message(&format!(
                    "set i /a/; variable x; x.up=1.9; equations e(i), f; e(i).. {row}; f.. x =l= 1.8;
                     model m /all/; solve m using {kind} min x;"
                ));
                let wanted = "No solution confirmed; e(a): constants cancel or are rounded away";
                assert!(text.starts_with(wanted), "{kind} {row}: {text}");
            }
        }
    }

    #[test]
    fn a_row_out_of_reach_is_named() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        for (row, named) in [("x+y =e= 3", true), ("x+y =l= 3", false)] {
            let text = message(&format!(
                "variable z; positive variables x, y; x.up=1; y.up=1; equations o, e;
                 o.. z =e= sqr(x-1)+exp(y); e.. {row}; model m /all/; solve m using nlp min z;"
            ));
            assert_eq!(
                text.contains("; the model has no solution: e cannot hold within the bounds"),
                named,
                "{text}"
            );
        }
    }
}
