//! Data operands that are finite although some of their parts are not,
//! such as 1/(INF + 1) or min(cap, 5) without a cap.
use super::{Builder, Op, Step};
use crate::proof::sign;

fn infinite(ops: &[Step]) -> Option<f64> {
    match ops {
        [Step::Number(x)] if x.is_infinite() => Some(*x),
        _ => None,
    }
}
fn unbounded(ops: &[Step]) -> bool {
    ops.iter()
        .any(|op| matches!(op, Step::Number(x) if !x.is_finite()))
}

/// Apply the limits that hold exactly. INF - INF, or a function without
/// such a limit, stays as written.
fn limits(ops: &[Step]) -> Option<Vec<Step>> {
    let mut stack: Vec<Vec<Step>> = Vec::new();
    for &op in ops {
        let start = stack.len().checked_sub(op.arity())?;
        let args = stack.split_off(start);
        let ends = args.iter().map(|a| infinite(a)).collect::<Vec<_>>();
        let limit = match (op, ends.as_slice()) {
            (Step::Neg, [Some(x)]) => Some(vec![Step::Number(-x)]),
            (Step::Function("sign"), [Some(x)]) => Some(vec![Step::Number(x.signum())]),
            (Step::Extremum(min), [a, b]) if a.is_some() || b.is_some() => {
                let neutral = if min {
                    f64::INFINITY
                } else {
                    f64::NEG_INFINITY
                };
                Some(if *a == Some(neutral) {
                    args[1].clone()
                } else if *b == Some(neutral) {
                    args[0].clone()
                } else {
                    vec![Step::Number(-neutral)]
                })
            }
            (Step::Binary(Op::Add | Op::Sub), [Some(x), None]) if !unbounded(&args[1]) => {
                Some(vec![Step::Number(*x)])
            }
            (Step::Binary(op @ (Op::Add | Op::Sub)), [None, Some(x)]) if !unbounded(&args[0]) => {
                Some(vec![Step::Number(if op == Op::Sub { -x } else { *x })])
            }
            (Step::Binary(op @ (Op::Add | Op::Sub)), [Some(x), Some(y)])
                if (x == y) == (op == Op::Add) =>
            {
                Some(vec![Step::Number(*x)])
            }
            (Step::Binary(Op::Mul), [Some(x), Some(y)]) => Some(vec![Step::Number(x * y)]),
            // The sign of the finite operand has to be certain. Zero has none.
            (Step::Binary(Op::Mul | Op::Div), [Some(x), None]) if !unbounded(&args[1]) => {
                sign(&args[1]).map(|s| vec![Step::Number(x * s)])
            }
            (Step::Binary(Op::Mul), [None, Some(x)]) if !unbounded(&args[0]) => {
                sign(&args[0]).map(|s| vec![Step::Number(x * s)])
            }
            (Step::Binary(Op::Div), [None, Some(_)]) if !unbounded(&args[0]) => {
                Some(vec![Step::Number(0.)])
            }
            _ => None,
        };
        stack.push(limit.unwrap_or_else(|| {
            let mut all = args.concat();
            all.push(op);
            all
        }));
    }
    (stack.len() == 1).then(|| stack.pop())?
}

impl Builder<'_> {
    /// Give the solver the finite value of a data operand with infinite
    /// parts. The verification still sees how it was computed. Where it
    /// could not follow, as for INF - INF, it withholds the verdict.
    pub(super) fn settle_infinite(&mut self, ops: &mut Vec<Step>, start: usize, value: f64) {
        if !unbounded(&ops[start..]) {
            return;
        }
        let written = ops[start..].to_vec();
        self.truncate(ops, start);
        ops.push(Step::Number(value));
        match limits(&written) {
            Some(written) if !unbounded(&written) => {
                self.vanished.replace(start, start + 1, written);
            }
            _ => {
                self.constants.undefined();
                self.undefined_row = true;
            }
        }
    }
}

#[cfg(all(test, feature = "native"))]
mod tests {
    use crate::{Job, run};

    #[test]
    fn finite_operands_with_infinite_parts_are_solved() {
        for (row, status) in [
            ("x*max(-s,1) =g= 1", 1),
            ("x + 2/(s+1) =g= 1", 1),
            ("x + min(3-(-s),2) =g= 3", 1),
            ("sign(s)*x =g= 1", 1),
            // The value of INF - INF is a convention. It proves nothing.
            ("x + (s-s) =g= 1", 7),
            ("x =g= 1 + (s-s)", 7),
            ("x + sum(i,(p(i)-p(i))*x) =g= 1", 7),
        ] {
            let out = run(&Job {
                source: format!(
                    "set i/a,b/; parameter p(i)/a 1,b inf/; scalar s/inf/; variables x,z;
                     equations d,e; d..z=e=x; e..{row}; model m/all/; solve m using lp min z;"
                ),
                ..Job::default()
            });
            assert_eq!(out["solves"][0]["model_status"], status, "{row}: {out}");
            assert_eq!(out["solves"][0]["objective"], 1., "{row}: {out}");
        }
    }

    #[test]
    fn an_infinite_cap_keeps_its_verdict_under_a_factor_of_certain_sign() {
        for (operand, status) in [
            ("min(cap,5)", 1),
            ("min(2*cap,5)", 1),
            ("min(cap*eff,5)", 1),
            ("min(cap/2,5)", 1),
            ("min(cap+cap,5)", 1),
            ("min(cap*cap,5)", 1),
            ("max(-cap-cap,5)", 1),
            ("max(-3*cap,5)", 1),
            ("max(cap/(eff-1),5)", 1),
            ("5+1/(2*cap)", 1),
            ("min(cap*((1e16+1)-1e16+2),5)", 1),
            // Rounding makes these factors negative. They are 0 and 0.5.
            ("max(cap*((1e16+1)-1e16-1),5)", 7),
            ("max(cap*((1e16+1)-1e16-0.5),5)", 7),
            ("max(cap/((1e16+1)-1e16-1),5)", 7),
            ("exp(-cap)+5", 7),
            ("5+(cap-cap)", 7),
            ("5+(2*cap-cap)", 7),
        ] {
            let out = run(&Job {
                source: format!(
                    "scalars cap/inf/, eff/0.5/; variable x; equation e;
                     e..x=g={operand}; model m/all/; solve m using lp min x;"
                ),
                ..Job::default()
            });
            assert_eq!(out["solves"][0]["model_status"], status, "{operand}: {out}");
            assert_eq!(out["solves"][0]["objective"], 5., "{operand}: {out}");
        }
    }

    #[test]
    fn a_convention_proves_neither_infeasibility_nor_an_unbounded_model() {
        for (row, bounds, hold) in [
            ("x + (s-s) =g= 1", "x.up=0;", 0),
            ("x + (s-s) =l= 1", "", 0),
            ("(s-s)*x =g= 1", "", 1),
            ("(s-s) =g= 1", "", 0),
        ] {
            let out = run(&Job {
                source: format!(
                    "scalar s/inf/; variables x,z; {bounds} equations d,e; d..z=e=x;
                     e..{row}; model m/all/; m.holdfixed={hold}; solve m using lp min z;"
                ),
                ..Job::default()
            });
            assert_eq!(out["solves"][0]["model_status"], 7, "{row}: {out}");
            assert_eq!(out["solves"][0]["solve_status"], 4, "{row}: {out}");
        }
    }

    #[test]
    fn the_first_data_operand_reports_its_own_error() {
        for (row, message) in [
            (
                "x*(0*s) + 1/0 =g= 1",
                "Undefined multiplication of zero and infinity",
            ),
            (
                "x + s + 1/0 =g= 1",
                "Non-finite numeric value (inf) in equation expression",
            ),
            (
                "x*1e299*1e10 =g= 1",
                "Non-finite numeric value (inf) in expression",
            ),
            ("x + 1/0 + s =g= 1", "Division by zero"),
            // Nonlinear functions of variables that cancel come first too.
            (
                "log(x-x) =e= -s",
                "Domain error in log(0.0): argument must be > 0",
            ),
            (
                "log(x-x) =e= na",
                "Domain error in log(0.0): argument must be > 0",
            ),
            (
                "log(x-x) + 1/0 =e= 1",
                "Domain error in log(0.0): argument must be > 0",
            ),
        ] {
            let out = run(&Job {
                source: format!(
                    "scalar s/inf/; variable x; equation e;
                     e..{row}; model m/all/; solve m using lp min x;"
                ),
                ..Job::default()
            });
            assert_eq!(out["error"]["message"], message, "{row}: {out}");
        }
    }
}
