//! Decide constant equations while the original column bounds are still
//! available. A zero *collected* coefficient need not be zero as written.
//! Repeated uses of the same column have the same value throughout.
use super::{Exact, Step, interval_of};
use crate::error::{Diagnostic, Result};
use crate::generate::{Column, Problem};
use crate::results::Solution;
use num_traits::{Signed, ToPrimitive, Zero};

#[derive(Clone, Default)]
pub(crate) struct Decisions {
    pub infeasible: bool,
    /// A dropped row that could not be decided. It can only remove points.
    uncertain: bool,
    /// The sign of a written condition is unknown, so rows or terms may
    /// be missing from the generated model or wrongly included in it.
    condition: bool,
    free: Vec<(usize, &'static str)>,
}

enum Verdict {
    Holds([f64; 2]),
    Violated(f64),
    Unknown,
}

fn holds(sense: &str, interval: Option<[f64; 2]>) -> Verdict {
    let Some([lo, hi]) = interval else {
        return Verdict::Unknown;
    };
    let min = if sense == "l" {
        f64::NEG_INFINITY
    } else {
        -1e-6
    };
    let max = if sense == "g" { f64::INFINITY } else { 1e-6 };
    if lo >= min && hi <= max {
        Verdict::Holds([lo, hi])
    } else if hi < min || lo > max {
        Verdict::Violated(lo.max(-hi))
    } else {
        Verdict::Unknown
    }
}

fn bounds(ops: &[Step], cols: &[Column]) -> Option<[f64; 2]> {
    let mut point = true;
    let mut leaves = Vec::with_capacity(ops.len());
    for &s in ops {
        leaves.push(match s {
            Step::Column(j) if cols.get(j)?.lo == cols[j].up => Step::Number(cols[j].lo),
            Step::Column(_) | Step::Absent(_) => {
                point = false;
                s
            }
            _ => s,
        });
    }
    if !point {
        // Simplify a difference only inside its own additive subtree.
        // For example sqrt(x-x) is identically zero but sqrt(x)-sqrt(x)
        // is not defined throughout an unrestricted x domain.
        let mut simplified = leaves.clone();
        for step in &mut simplified {
            if let Step::Column(j) = *step {
                *step = Step::Absent(usize::MAX - j);
            }
        }
        super::remove_additive_cancellations(&mut simplified);
        if !simplified.iter().any(|op| matches!(op, Step::Absent(_))) {
            leaves = simplified;
            point = true;
        }
    }
    #[cfg(feature = "native")]
    if point {
        // The reference uses two directed decimal precisions. Retain its
        // uncertainty even if a rational simplification would erase it.
        if let Some(interval) = crate::decimal::interval(&leaves, &[]) {
            return Some(interval);
        }
        if let Some(interval) = crate::tape::enclosure::original(&leaves, &[]) {
            return Some(interval);
        }
    }
    #[cfg(not(feature = "native"))]
    let _ = point;
    interval_of(&Exact::rebuild(&leaves)?, |j| {
        let c = cols.get(j)?;
        Some([c.lo, c.up])
    })
}

/// Rounding the decimals of a program can unbalance a constant row that
/// holds exactly as written. Decide it for the decimals, without a
/// tolerance. A column that is not fixed must cancel completely.
fn holds_as_written(sense: &str, ops: &[Step], cols: &[Column]) -> bool {
    let value = Exact::with_numbers(ops, super::decimal).and_then(|form| {
        form.value(|j| {
            let c = cols.get(j)?;
            (c.lo == c.up).then(|| super::decimal(c.lo)).flatten()
        })
    });
    value.is_some_and(|v| !super::violates(sense, &v, &super::Q::zero()))
}

fn gap_text(gap: f64) -> String {
    let sci = format!("{gap:.5e}");
    let Some((m, e)) = sci.split_once('e') else {
        return sci;
    };
    let e = e.parse::<i32>().unwrap_or_default();
    if !(-4..6).contains(&e) {
        return format!("{}e{e:+03}", m.trim_end_matches('0').trim_end_matches('.'));
    }
    let raw = format!("{gap:.prec$}", prec = (5 - e) as usize);
    if raw.contains('.') {
        raw.trim_end_matches('0').trim_end_matches('.').into()
    } else {
        raw
    }
}

impl Decisions {
    /// Sign of the difference in the original comparison. An interval
    /// containing zero cannot decide a branch unless it is a singleton.
    pub(crate) fn check_condition(&mut self, ops: &[Step], op: crate::arithmetic::Op, found: bool) {
        let settled = bounds(ops, &[]).is_some_and(|[lo, hi]| {
            if lo <= 0. && hi >= 0. && lo < hi {
                return false;
            }
            crate::arithmetic::binary(op, lo, 0., 0)
                .is_ok_and(|v| crate::arithmetic::truth(v) == found)
        });
        // The program compares decimals. If they agree with the branch
        // taken, their rounding to binary does not matter.
        let written = || {
            Exact::with_numbers(ops, super::decimal).is_some_and(|form| {
                let sign = form.offset.signum().to_f64();
                form.constant()
                    && sign.is_some_and(|v| {
                        crate::arithmetic::binary(op, v, 0., 0)
                            .is_ok_and(|v| crate::arithmetic::truth(v) == found)
                    })
            })
        };
        self.condition |= !settled && !written();
    }

    pub fn eliminated(
        &mut self,
        ops: &[Step],
        cols: &[Column],
        sense: &str,
        line: usize,
        name: &str,
    ) -> Result<()> {
        match holds(sense, bounds(ops, cols)) {
            Verdict::Holds(_) => (),
            _ if holds_as_written(sense, ops, cols) => (),
            // The row itself may be absent. The verdict is withheld later.
            Verdict::Violated(_) if self.condition => (),
            Verdict::Violated(gap) => {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "Equation {name} has only fixed variables or terms that cancel and is infeasible by {}",
                        gap_text(gap)
                    ),
                ));
            }
            Verdict::Unknown => self.uncertain = true,
        }
        Ok(())
    }

    pub fn check(&mut self, p: &Problem, objective: bool) {
        let fixed = std::cell::OnceCell::new();
        for (i, row) in p.rows.iter().enumerate() {
            if row.sense == "n" || row.pair.is_some() {
                continue;
            }
            let fixed_column = |j: usize| p.cols[j].lo == p.cols[j].up;
            let constant = if let Some(a) = &row.affine {
                a.terms.keys().all(|&j| fixed_column(j))
            } else {
                row.folded.iter().all(|step| match *step {
                    Step::Column(j) => fixed_column(j),
                    Step::Absent(_) => false,
                    _ => true,
                })
            };
            if !constant {
                continue;
            }
            match holds(row.sense, bounds(&row.expression, &p.cols)) {
                Verdict::Violated(_) | Verdict::Unknown
                    if holds_as_written(row.sense, &row.expression, &p.cols) => {}
                Verdict::Violated(_) => {
                    self.infeasible = true;
                    return;
                }
                Verdict::Unknown => self.uncertain = true,
                Verdict::Holds([lo, hi]) if lo == hi => {
                    let x = fixed.get_or_init(|| {
                        p.cols
                            .iter()
                            .map(|v| if v.lo == v.up { v.lo } else { 0. })
                            .collect::<Vec<_>>()
                    });
                    if row.residual(x).ok() == Some(lo) {
                        continue;
                    }
                }
                Verdict::Holds(_) => (),
            }
            // An optimization solver must not reject a certified row
            // because it evaluated rounded coefficients instead. Square
            // systems count every row and keep their original senses.
            if objective {
                self.free.push((i, row.sense));
            }
        }
    }

    pub fn solve(
        &self,
        p: &mut Problem,
        run: impl FnOnce(&Problem, bool) -> Result<Solution>,
    ) -> Result<Solution> {
        for &(i, _) in &self.free {
            p.rows[i].sense = "n";
        }
        let candidate = run(p, self.infeasible);
        for &(i, sense) in &self.free {
            p.rows[i].sense = sense;
        }
        let mut out = candidate?;
        let unknown = match out.model_status {
            1 | 2 | 3 | 8 | 16 => self.uncertain || self.condition,
            4 | 5 | 10 => self.condition,
            _ => false,
        };
        if unknown {
            out.model_status = 7;
            out.solve_status = 4;
            if self.condition {
                out.bound = None;
                out.gap = None;
            }
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::arithmetic::Op;
    use Step::{Binary, Function, Number};

    #[test]
    fn cancellation_keeps_column_identities_and_one_sided_bounds() {
        let x = Step::Column(0);
        let y = Step::Column(1);
        let create = |lo, up| crate::generate::Column {
            name: "x".into(),
            key: vec![],
            lo,
            up,
            initial: 0.,
            integer: false,
        };
        let cols = [create(2., f64::INFINITY), create(f64::NEG_INFINITY, -2.)];
        assert_eq!(
            bounds(&[x, y, Binary(Op::Sub)], &cols),
            Some([4., f64::INFINITY])
        );
        assert_eq!(bounds(&[x, x, Binary(Op::Sub)], &cols), Some([0., 0.]));
        assert!(matches!(
            holds("e", bounds(&[x, y, Binary(Op::Add)], &cols)),
            Verdict::Unknown
        ));
    }
    #[test]
    #[cfg(feature = "native")]
    fn variable_cancellation_stays_inside_the_function() {
        if !opengams_native::precise::available() {
            return;
        }
        let cols = [Column {
            name: "x".into(),
            key: vec![],
            lo: -1.,
            up: 1.,
            initial: 0.,
            integer: false,
        }];
        let x = Step::Column(0);
        let sqrt = Function("sqrt");
        let sub = Binary(Op::Sub);
        assert_eq!(bounds(&[x, x, sub, sqrt], &cols), Some([0., 0.]));
        assert!(bounds(&[x, sqrt, x, sqrt, sub], &cols).is_none());
    }
    #[test]
    fn lost_units_do_not_cross_discontinuities() {
        let ops = [
            Number(1e16),
            Number(1.),
            Binary(Op::Add),
            Number(1e16),
            Binary(Op::Sub),
            Function("round"),
        ];
        assert!(matches!(holds("e", bounds(&ops, &[])), Verdict::Unknown));
        assert_eq!(gap_text(0.000010000000125), "1e-05");
        assert_eq!(gap_text(0.123456789), "0.123457");
        assert_eq!(gap_text(100000.), "100000");
    }
}
