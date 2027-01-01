//! Which equation is to blame if a solve gives no solution. These words
//! never change a verdict.
use super::Solution;
use crate::generate::{Problem, Row, full};
use crate::proof::{row_changed, uncertainty::peak};
use crate::runtime::Runtime;
use std::cell::OnceCell;

/// Whether floats give a nonlinear row another value than its source has,
/// by more than the tolerance for a violation and the rounding of its terms.
fn differs(row: &Row, x: &[f64]) -> bool {
    let (Ok(seen), Some([lo, hi]), Some(peak)) = (row.residual(x), row.interval(x), peak(row, x))
    else {
        return false;
    };
    let gap = (lo - seen).max(seen - hi);
    let rounding = row.folded.len() as f64 * f64::EPSILON * peak;
    gap.is_finite() && gap > 1e-6 * seen.abs().max(1.) + rounding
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
    /// The equations of a complementarity problem that do not hold, though
    /// their variables could move. A fixed variable is meant to drop one.
    pub(super) fn missed(&self, p: &Problem, result: &Solution) -> Option<String> {
        let free = |r: &&Row| {
            let column = r.pair.map(|j| &p.cols[j]);
            column.is_some_and(|v| v.lo != v.up)
        };
        let rows: Vec<_> = result.redefined("mcp", p).filter(free).collect();
        let name = |row: &&Row| {
            let v = &p.cols[row.pair.unwrap_or_default()];
            format!(
                "{} with {}",
                full(&self.labels, &row.name, &row.key),
                full(&self.labels, &v.name, &v.key)
            )
        };
        let mut names = rows.iter().take(3).map(name).collect::<Vec<_>>().join(", ");
        if rows.len() > 3 {
            names += ", ...";
        }
        match rows.len() {
            0 => None,
            1 => Some(format!(
                "1 equation is not satisfied, because its variable is at its bound (REDEF): {names}"
            )),
            n => Some(format!(
                "{n} equations are not satisfied, because their variables are at a bound (REDEF): {names}"
            )),
        }
    }

    /// The result with the reason why it is no solution, if one is known.
    pub(super) fn explained(&self, kind: &str, p: &Problem, result: &Solution) -> Option<Solution> {
        if kind == "mcp" {
            let note = self.missed(p, result)?;
            let mut result = result.clone();
            if result.silent() {
                result.message += result.ending();
            }
            result.message += "; ";
            result.message += &note;
            return Some(result);
        }
        if !result.silent() || result.asked.is_some() || kind == "cns" {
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
    fn rounding_of_large_terms_is_no_lost_constant() {
        use super::differs;
        use crate::algebra::Step::{Binary, Column, Function, Number};
        use crate::arithmetic::Op;
        if !opengams_native::precise::available() {
            return;
        }
        // 0.1*sqr(x) + 0.2*sqr(x) - 0.3*sqr(x), and the same with a lost 1
        let mut expression = Vec::new();
        for (i, c) in [0.1, 0.2, -0.3].into_iter().enumerate() {
            expression.extend([Column(0), Function("sqr"), Number(c), Binary(Op::Mul)]);
            if i > 0 {
                expression.push(Binary(Op::Add));
            }
        }
        let mut row = crate::generate::Row {
            name: "e".into(),
            key: vec![],
            sense: "e",
            folded: expression.clone(),
            expression,
            affine: None,
            rhs: 0.,
            level_shift: 0.,
            line: 1,
            pair: None,
        };
        assert!(row.residual(&[12345678.9]).unwrap().abs() > 1e-6);
        assert!(!differs(&row, &[12345678.9]));
        row.expression.extend([Number(1.), Binary(Op::Add)]);
        assert!(differs(&row, &[12345678.9]) && differs(&row, &[1.]));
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
