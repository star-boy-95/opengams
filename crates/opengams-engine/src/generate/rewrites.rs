//! Symbolic functions expressed in the primitive operations of the tape.
//! Expand before constant folding. Source certification must still see,
//! for example, the additions inside a polynomial argument.
use super::{Builder, Diagnostic, Env, Id, Op, Result, Runtime, Step};

impl Builder<'_> {
    /// A rounded-away term can put mod on the other side of a jump.
    /// Only substitute an operand when its value as written agrees.
    fn mod_operand(
        &mut self,
        rt: &Runtime<'_>,
        env: &Env,
        id: Id,
        ops: &mut Vec<Step>,
    ) -> Result<f64> {
        if self.varying[id] {
            return Err(self.endogenous(rt, id));
        }
        let start = ops.len();
        self.expr(rt, id, env, ops)?;
        let value = if let [Step::Number(n)] = ops[start..]
            && n.is_finite()
        {
            n
        } else {
            let value = rt.eval(id, env)?;
            ops.extend([Step::Number(value), Step::Binary(Op::Sub)]);
            if !crate::proof::exactly_zero(&ops[start..]) {
                return Err(Diagnostic::gap(
                    rt.program.exprs[id].line,
                    "unverified constant argument to mod()",
                ));
            }
            self.constants.check_condition(&ops[start..], Op::Eq, true);
            value
        };
        self.truncate(ops, start);
        Ok(value)
    }

    pub(super) fn expand(
        &mut self,
        rt: &Runtime<'_>,
        env: &Env,
        name: &str,
        args: &[Id],
        line: usize,
        ops: &mut Vec<Step>,
    ) -> Result<bool> {
        match (name, args) {
            ("mod", [a, b]) => {
                let x = self.mod_operand(rt, env, *a, ops)?;
                let y = self.mod_operand(rt, env, *b, ops)?;
                let r = crate::arithmetic::call("mod", &[x, y], line)?;
                // A binary64 division can round across a jump, as in
                // 1 / 0.1. Reconstruct the quotient over exact rationals.
                use Step::{Binary, Function, Number};
                let proved = crate::proof::exactly_zero(&[
                    Number(x),
                    Number(y),
                    Number(x),
                    Number(y),
                    Binary(Op::Div),
                    Function("trunc"),
                    Binary(Op::Mul),
                    Binary(Op::Sub),
                    Number(r),
                    Binary(Op::Sub),
                ]);
                #[cfg(feature = "native")]
                let proved = proved && crate::decimal::confirms_remainder(x, y, r);
                if !proved {
                    return Err(Diagnostic::gap(
                        line,
                        "unverified constant remainder in mod()",
                    ));
                }
                ops.push(Number(r));
            }
            ("poly", [x, coefficients @ ..]) if (3..=21).contains(&coefficients.len()) => {
                // Emit a0 + x * (a1 + x * (...)) in postfix order. The
                // order matters both for rounding and column registration.
                for (i, &c) in coefficients.iter().enumerate() {
                    if i != 0 {
                        self.expr(rt, *x, env, ops)?;
                    }
                    self.expr(rt, c, env, ops)?;
                }
                for _ in 1..coefficients.len() {
                    ops.extend([Step::Binary(Op::Mul), Step::Binary(Op::Add)]);
                }
            }
            ("edist", xs) if !xs.is_empty() => {
                for (i, &x) in xs.iter().enumerate() {
                    self.expr(rt, x, env, ops)?;
                    ops.push(Step::Function("sqr"));
                    if i != 0 {
                        ops.push(Step::Binary(Op::Add));
                    }
                }
                ops.push(Step::Function("sqrt"));
            }
            ("centropy", [x, y, z @ ..]) if z.len() <= 1 => {
                self.expr(rt, *x, env, ops)?;
                for &v in [x, y] {
                    self.expr(rt, v, env, ops)?;
                    if let Some(&v) = z.first() {
                        self.expr(rt, v, env, ops)?;
                    } else {
                        ops.push(Step::Number(1e-20));
                    }
                    ops.push(Step::Binary(Op::Add));
                }
                ops.extend([
                    Step::Binary(Op::Div),
                    Step::Function("log"),
                    Step::Binary(Op::Mul),
                ]);
            }
            ("div" | "div0", [a, b]) => {
                self.expr(rt, *a, env, ops)?;
                self.expr(rt, *b, env, ops)?;
                ops.push(Step::Binary(Op::Div));
            }
            _ => return Ok(false),
        }
        Ok(true)
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;

    #[test]
    #[cfg(feature = "native")]
    fn signed_remainders_in_equations_use_constant_operands() {
        let out = run(&Job {
            source: "set i /a,b/; scalar n /3/; variables z, x(i); equations cost, fix(i);
                cost.. z=e=sum(i,mod(-7*ord(i),n)*x(i)) + mod(3.75,-1.5);
                fix(i)..x(i)=e=ord(i); model p/all/; option lp=simplex; solve p using lp min z;"
                .into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["objective"], -4.25, "{out}");
        assert_eq!(out["solves"][0]["duals"], json!([1., -1., -2.]));
    }

    #[test]
    fn a_remainder_cannot_hide_cancellation_or_a_decision_variable() {
        for (expr, error) in [
            ("mod((1e16+1)-1e16,3)", "unsupported"),
            ("mod(7,(1e16+1)-1e16+2)", "unsupported"),
            #[cfg(feature = "native")]
            ("mod(1e200,1)", "unsupported"),
            ("mod(x,3)", "error"),
            ("mod(\n2,0)", "error"),
        ] {
            let out = run(&Job {
                source: format!(
                    "variables x,z; equation f; f.. z=e={expr}; model p/all/; solve p using lp min z;"
                ),
                options: crate::Options {
                    check_only: true,
                    ..Default::default()
                },
            });
            assert_eq!(out[error]["line"], 1, "{expr}: {out}");
            assert!(out["solves"].as_array().unwrap().is_empty());
        }
    }

    #[test]
    #[cfg(feature = "native")]
    fn a_division_rounded_to_an_integer_does_not_erase_the_remainder() {
        let out = run(&Job {
            source: "variable z; equation e; e.. z=e=mod(1,0.1);
                model p/all/; option lp=simplex; solve p using lp min z;"
                .into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 1, "{out}");
        assert_eq!(out["solves"][0]["objective"], 1. % 0.1);
    }

    #[test]
    #[cfg(feature = "native")]
    fn a_search_at_iterlim_can_still_price_the_integer_solution() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let out = run(&Job {
            source: "option iterlim=1, mip=highs; set i /1*9/; binary variable b(i); variable z;
                equations cap,gain; cap.. sum(i,ord(i)*b(i)) =l= 20;
                gain.. z =e= sum(i,mod(7*ord(i),11)*b(i));
                model m /all/; solve m using mip maximizing z;"
                .into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["duals"][1], 1., "{out}");
        assert_eq!(out["state"]["models"]["m"]["results"]["marginals"], 1.);
    }

    #[test]
    fn polynomials_expand_before_presolving() {
        let source = "variables x,z;equations o,c;o..z=e=poly(x,1,2,0);c..x=g=3; model m/all/;option lp=simplex; solve m using lp min z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        #[cfg(feature = "native")]
        assert_eq!(out["solves"][0]["primal"], json!([7., 3.]), "{out}");
        #[cfg(not(feature = "native"))]
        assert_ne!(out["unsupported"], json!(null));
    }

    #[cfg(feature = "native")]
    #[test]
    fn an_argument_lost_to_rounding_cannot_yield_an_optimum() {
        let source = "variable x;equation e;e..x=g=poly((1e16+1)-1e16,1,1,1);model m/all/;option lp=simplex;solve m using lp min x;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 7, "{out}");
    }
}
